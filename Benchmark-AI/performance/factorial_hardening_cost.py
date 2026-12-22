#!/usr/bin/env python3
"""Controlled factorial for the hardening-cost claim.

The published figures (x2.48 correlated, x28.1 de-correlated) came from two
separate runs whose baselines differed by 8x, so they were not two levels of
one controlled factor. This runs the full 2x2 in a single container and a
single session:

    predicate form  in {correlated, decorrelated}
    build           in {hardened, baseline}        (baseline = hardening reverted)

and additionally varies *policy size* (the number of attribute constraints
attached to the permission being read) at a fixed predicate form, so the
"cost is governed by predicate shape, not policy size" claim has a
measurement for both halves instead of one.

Hardened is measured first for both predicate forms, then the hardening
revert is applied in place and both forms are measured again; the revert is
one-way, so this ordering is required.

Usage: python3 factorial_hardening_cost.py [seeds] [repeats] [measured]
"""

import json
import math
import statistics
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import psycopg


def log(m):
    print(m, file=sys.stderr, flush=True)

BENCH = Path(__file__).resolve().parents[1]
ROOT = BENCH.parent
CHANGELOG = BENCH / "sql/changelog.xml"
FIXTURE = BENCH / "sql/fixture.sql"
RLS_POLICY = ROOT / "ADAM/4_INSERT/INSERT-RLS-POLICY.sql"
REVERT = BENCH / "owasp/A01-REVERT-HARDENING.sql"

TENANT, USER, WARMUP = "tenantA", "nurse", 20
DSN = ""

CORRELATED = """(
              SELECT count(*) FROM view_all_access_attributes a
              WHERE a.relation_type = 'permissions' AND a.id = p.id
                AND fn_check_attributes((SELECT get_current_user_attributes()), a.attribute) IS NOT TRUE
          ) = 0"""

DECORRELATED = """NOT EXISTS (
              SELECT 1 FROM view_all_access_attributes a
              WHERE a.id = p.id AND a.relation_type = 'permissions'
                AND fn_check_attributes((SELECT get_current_user_attributes()), a.attribute) IS NOT TRUE
          )"""


def sql_files(cl: Path) -> list[Path]:
    out: list[Path] = []
    for node in ET.parse(cl).getroot():
        if node.tag.endswith("include"):
            out.extend(sql_files((cl.parent / node.attrib["file"]).resolve()))
        elif node.tag.endswith("changeSet"):
            out.extend((cl.parent / c.attrib["path"]).resolve()
                       for c in node if c.tag.endswith("sqlFile"))
    return out


def bootstrap():
    global DSN
    name = "adam-factorial-" + uuid.uuid4().hex[:12]
    subprocess.run(["docker", "run", "--detach", "--name", name, "--cpus=1",
                    "--memory=1g", "--publish", "127.0.0.1::5432",
                    "--env", "POSTGRES_HOST_AUTH_METHOD=trust",
                    "--env", "POSTGRES_DB=validation", "postgres:18.6"],
                   check=True, stdout=subprocess.DEVNULL)
    port = subprocess.check_output(["docker", "port", name, "5432/tcp"],
                                   text=True).strip().split(":")[-1]
    DSN = f"host=127.0.0.1 port={port} dbname=validation"
    deadline = time.monotonic() + 90
    while subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1",
                          "-U", "postgres", "-d", "validation"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        if time.monotonic() > deadline:
            raise TimeoutError("not ready")
        time.sleep(0.5)
    with psycopg.connect(DSN, user="postgres", autocommit=True) as a:
        a.execute("CREATE SCHEMA adam; SET search_path TO adam, public")
        for p in sql_files(CHANGELOG):
            a.execute(p.read_text())
        a.execute(FIXTURE.read_text())
        a.execute(RLS_POLICY.read_text())
    return name


def admin():
    c = psycopg.connect(DSN, user="postgres", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id','postgres',false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def app(attrs=None):
    """Application session. After the hardening revert, attributes are read from
    the session rather than the stored binding, so they are supplied here too."""
    c = psycopg.connect(DSN, user="read_validation", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id',%s,false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes',%s,false)",
              (USER, TENANT, json.dumps(attrs or {})))
    return c


def install(a, predicate):
    pol = FIXTURE.read_text().split("CREATE POLICY validation_select", 1)[1]
    pol = "CREATE POLICY validation_select" + pol
    if pol.count(CORRELATED) != 2:
        raise RuntimeError("fixture policy no longer matches the expected predicate")
    a.execute("DROP POLICY validation_select ON protected_records")
    a.execute("DROP POLICY validation_update ON protected_records")
    a.execute(pol.replace(CORRELATED, predicate))


def seed(a, n):
    ids = []
    for _ in range(n):
        rid = "fx-" + uuid.uuid4().hex[:10]
        ids.append(rid)
        a.execute("INSERT INTO protected_records(id,tenant_id,consent,value) "
                  "VALUES (%s,%s,TRUE,0)", (rid, TENANT))
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('users',%s,'assigned','etapes',%s,%s)",
                  (USER, rid, TENANT))
    return ids


def attach_attributes(a, k):
    """Set exactly k satisfiable attribute constraints on every can_read permission.

    The subject's attributes are updated to satisfy all of them, so the read
    stays authorized and only the amount of policy to evaluate changes.
    """
    a.execute("DELETE FROM permissions_attributes")
    for i in range(k):
        a.execute(
            "INSERT INTO permissions_attributes(permission_id, is_inheritable, attribute) "
            "SELECT id, false, %s::jsonb FROM permissions WHERE relation='can_read'",
            (json.dumps([{"key": f"k{i}", "operator": "IS", "value": ["v"]}]),))
    a.execute("UPDATE users_per_pg_user SET user_attributes = %s::jsonb "
              "WHERE pg_user='read_validation' AND user_id=%s",
              (json.dumps({f"k{i}": "v" for i in range(k)}), USER))
    a.execute("ANALYZE")


def nearest(v, p):
    s = sorted(v)
    return s[max(int(math.ceil(p / 100.0 * len(s))) - 1, 0)]


def measure(c, ids, repeats, measured):
    q = ("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) "
         "SELECT id, value FROM protected_records WHERE id = %s")
    ex, pl = [], []
    for i in range(WARMUP):
        c.execute(q, (ids[i % len(ids)],)).fetchone()
    for _ in range(repeats):
        for i in range(measured):
            r = c.execute(q, (ids[i % len(ids)],)).fetchone()[0][0]
            ex.append(r["Execution Time"]); pl.append(r["Planning Time"])
    return {"n": len(ex),
            "exec_p50": round(nearest(ex, 50), 4),
            "exec_p95": round(nearest(ex, 95), 4),
            "exec_min": round(min(ex), 4), "exec_max": round(max(ex), 4),
            "exec_stdev": round(statistics.pstdev(ex), 4),
            "plan_p50": round(nearest(pl, 50), 4)}


def main():
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 300
    repeats = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    measured = int(sys.argv[3]) if len(sys.argv) > 3 else 100

    log("bootstrap...")
    name = bootstrap()
    log("bootstrap done")
    try:
        a = admin()
        log(f"seeding {seeds}...")
        ids = seed(a, seeds)
        log("seed done")
        attach_attributes(a, 1)
        ATTRS = {"k0": "v"}
        c = app(ATTRS)
        out = {"seeds": seeds, "repeats": repeats, "measured_per_repeat": measured,
               "container_limits": "1 CPU, 1 GiB",
               "design": "2 predicate forms x 2 builds, one container, one session",
               "server_version": a.execute("SHOW server_version").fetchone()[0],
               "cells": {}, "policy_size": {}}

        # --- 2x2: hardened first, then revert in place (revert is one-way) ---
        for form, pred in (("correlated", CORRELATED), ("decorrelated", DECORRELATED)):
            install(a, pred)
            log(f"measure hardened/{form}")
            out["cells"][f"hardened/{form}"] = measure(c, ids, repeats, measured)

        a.execute(REVERT.read_text())
        c.close(); c = app(ATTRS)
        for form, pred in (("correlated", CORRELATED), ("decorrelated", DECORRELATED)):
            install(a, pred)
            log(f"measure baseline/{form}")
            out["cells"][f"baseline/{form}"] = measure(c, ids, repeats, measured)

        for form in ("correlated", "decorrelated"):
            h = out["cells"][f"hardened/{form}"]["exec_p50"]
            b = out["cells"][f"baseline/{form}"]["exec_p50"]
            out.setdefault("hardening_factor", {})[form] = round(h / b, 2) if b else None

        # --- policy size at fixed predicate form (hardening already reverted) ---
        install(a, CORRELATED)
        for k in (0, 1, 4, 16):
            attach_attributes(a, k)
            c.close(); c = app({f"k{i}": "v" for i in range(k)})
            log(f"measure policy_size k={k}")
            out["policy_size"][f"{k}_attributes"] = measure(c, ids, repeats, measured)

        print(json.dumps(out, indent=2))
        return 0
    finally:
        subprocess.run(["docker", "rm", "-f", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
