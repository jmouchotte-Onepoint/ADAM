#!/usr/bin/env python3
"""Vary the two derivation parameters the cost analysis identifies: model
fan-out b and chain depth d.

Every prior measurement held both constant, so the b^d bound in the paper was
argued rather than observed. This builds, in one container and one session, a
model whose fan-out and whose admitted chain length are set independently, and
measures what inserting one relation costs when derivation fires.

  b in {1, 2, 4, 8}     terminal permissions admitted per hop
  r in {1, 2, 3}        non-terminal role rewrites admitted per hop
  d in {1, 2, 3, 4, 5}  structural hops available ahead of the subject

d_max = 5 in the implementation, so d = 5 sits on the guard and d = 6 would be
truncated; the sweep stops at the guard rather than crossing it.

For each cell we record the wall time of the triggering INSERT (the trigger is
AFTER INSERT and runs inside the statement, so this is derivation cost), the
number of role and permission rows it materialises, and the maximum depth those
rows carry.

Usage: python3 derivation_parameters.py [repeats]
"""

import json
import random
import statistics
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import psycopg

BENCH = Path(__file__).resolve().parents[1]
ROOT = BENCH.parent
CHANGELOG = BENCH / "sql/changelog.xml"
FIXTURE = BENCH / "sql/fixture.sql"
RLS_POLICY = ROOT / "ADAM/4_INSERT/INSERT-RLS-POLICY.sql"

TENANT = "tenantA"
WARMUP = 2            # discarded per cell: the first inserts after a reset are cold
ORDER_SEED = 20261215  # fixed so the randomised cell order is reproducible
B_LEVELS = [1, 2, 4, 8]
D_LEVELS = [1, 2, 3, 4, 5]
R_LEVELS = [1, 2, 3]
DSN = ""


def log(m):
    print(m, file=sys.stderr, flush=True)


def sql_files(cl: Path) -> list[Path]:
    out: list[Path] = []
    for node in ET.parse(cl).getroot():
        if node.tag.endswith("include"):
            out.extend(sql_files((cl.parent / node.attrib["file"]).resolve()))
        elif node.tag.endswith("changeSet"):
            out.extend((cl.parent / c.attrib["path"]).resolve()
                       for c in node if c.tag.endswith("sqlFile"))
    return out


def bootstrap() -> str:
    global DSN
    name = "adam-derivation-" + uuid.uuid4().hex[:12]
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
            raise TimeoutError("PostgreSQL did not become ready")
        time.sleep(0.5)
    with psycopg.connect(DSN, user="postgres", autocommit=True) as a:
        a.execute("CREATE SCHEMA adam; SET search_path TO adam, public")
        for p in sql_files(CHANGELOG):
            a.execute(p.read_text())
        a.execute(FIXTURE.read_text())
        a.execute(RLS_POLICY.read_text())
    return name


def reset(a) -> None:
    """Return the instance to a constant state before each measured insert.

    Without this the derived tables grow monotonically across cells, so a cell
    measured late runs against a larger table than one measured early and the
    timings stop being comparable. Truncating also removes the accumulated
    chains; each cell rebuilds exactly what it needs.
    """
    a.execute("TRUNCATE permissions, roles, relations CASCADE")
    a.execute("DELETE FROM protected_records WHERE id LIKE 'st-%'")
    a.execute("VACUUM ANALYZE permissions, roles, relations")


def admin():
    c = psycopg.connect(DSN, user="postgres", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id','postgres',false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def install_model(a, b: int, d: int, tag: str) -> None:
    """Admit exactly b terminal permissions per hop over a chain of length d.

    `src` is the relation a subject holds on a step. One model row per hop
    rewrites it onto the next step (that is what lets depth grow), and b rows
    turn it into terminal permissions (that is the fan-out). Relation names are
    tagged per cell so cells cannot inherit each other's model rows.
    """
    src, edge = f"held_{tag}", f"parent_{tag}"
    a.execute("DELETE FROM model WHERE relation_source LIKE %s OR relation LIKE %s",
              (f"%_{tag}", f"%_{tag}"))

    # Seed: a subject-held relation on a step is itself admitted (BASE 1).
    a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
              "VALUES ('RELATIONS', %s, 'users', %s, 'etapes')", (src, src))
    # Fan-out: b terminal permissions admitted from that relation, at every hop.
    for i in range(b):
        a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
                  "VALUES ('PERMISSIONS', %s, 'users', %s, 'etapes')",
                  (src, f"perm{i}_{tag}"))
    # Depth: the structural edge must itself be an admitted relation before any
    # row carrying it can be inserted, then one rewrite consumes it per hop.
    if d > 1:
        a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
                  "VALUES ('RELATIONS', %s, 'etapes', %s, 'etapes')", (edge, edge))
        # The rewrite that carries depth must be a ROLES row: the recursive term
        # only joins model rows of type ROLES or PERMISSIONS, and only a
        # non-terminal candidate is expanded again. A RELATIONS row here is
        # never consumed and the walk stops after one hop.
        a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, "
                  "object_type, relation_origin) VALUES ('ROLES', %s, 'etapes', %s, 'etapes', %s)",
                  (src, src, edge))
        for i in range(b):
            a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, "
                      "object_type, relation_origin) VALUES ('PERMISSIONS', %s, 'etapes', %s, 'etapes', %s)",
                      (src, f"perm{i}_{tag}", edge))


def build_chain(a, d: int, tag: str) -> str:
    """Create d steps linked step_k --parent--> step_{k+1}, ahead of the subject.

    The chain is built before the triggering insert so that derivation has
    somewhere to walk; the insert measured later attaches the subject to its
    head.
    """
    edge = f"parent_{tag}"
    steps = []
    for k in range(d):
        sid = f"st-{tag}-{k}-{uuid.uuid4().hex[:6]}"
        a.execute("INSERT INTO protected_records(id, tenant_id, consent, value) "
                  "VALUES (%s,%s,TRUE,0)", (sid, TENANT))
        steps.append(sid)
    for k in range(d - 1):
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('etapes',%s,%s,'etapes',%s,%s)",
                  (steps[k], edge, steps[k + 1], TENANT))
    return steps[0]


def install_branching_model(a, r: int, d: int, tag: str) -> None:
    """Admit r non-terminal rewrites per hop instead of one.

    Part A varies the number of terminal permissions, which cannot compound
    because a terminal candidate is never expanded. What can compound is the
    number of *role* rewrites a hop admits, since each surviving candidate is
    expanded again. This installs r role names and lets every one of them
    rewrite to every other across a structural edge, so the frontier is
    multiplied by r at each hop.
    """
    src, edge = f"held_{tag}", f"parent_{tag}"
    roles = [f"g{i}_{tag}" for i in range(r)]
    a.execute("DELETE FROM model WHERE relation_source LIKE %s OR relation LIKE %s",
              (f"%_{tag}", f"%_{tag}"))
    a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
              "VALUES ('RELATIONS', %s, 'users', %s, 'etapes')", (src, src))
    a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
              "VALUES ('RELATIONS', %s, 'etapes', %s, 'etapes')", (edge, edge))
    # One terminal permission, held fixed, so only branching varies.
    a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, object_type) "
              "VALUES ('PERMISSIONS', %s, 'users', %s, 'etapes')", (src, f"perm_{tag}"))
    for g in roles:
        a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, "
                  "object_type, relation_origin) VALUES ('ROLES', %s, 'etapes', %s, 'etapes', %s)",
                  (src, g, edge))
        a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, "
                  "object_type, relation_origin) VALUES ('PERMISSIONS', %s, 'etapes', %s, 'etapes', %s)",
                  (g, f"perm_{tag}", edge))
        for h in roles:
            a.execute("INSERT INTO model(relation_type, relation_source, user_type, relation, "
                      "object_type, relation_origin) VALUES ('ROLES', %s, 'etapes', %s, 'etapes', %s)",
                      (g, h, edge))


def measure_branching(a, r: int, d: int, repeats: int) -> dict:
    times, roles_n, perms, depths = [], [], [], []
    for k in range(repeats + WARMUP):
        reset(a)
        tag = f"r{r}d{d}k{k}_" + uuid.uuid4().hex[:4]
        install_branching_model(a, r, d, tag)
        head = build_chain(a, d, tag)
        subject = f"subj-{tag}"
        a.execute("INSERT INTO users_per_pg_user(pg_user,user_id,tenant_id,user_attributes) "
                  "VALUES ('read_validation',%s,%s,'{}'::jsonb) ON CONFLICT DO NOTHING",
                  (subject, TENANT))
        br = a.execute("SELECT count(*) FROM roles").fetchone()[0]
        bp = a.execute("SELECT count(*) FROM permissions").fetchone()[0]
        t0 = time.perf_counter()
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('users',%s,%s,'etapes',%s,%s)",
                  (subject, f"held_{tag}", head, TENANT))
        if k >= WARMUP:
            times.append((time.perf_counter() - t0) * 1000)
        roles_n.append(a.execute("SELECT count(*) FROM roles").fetchone()[0] - br)
        perms.append(a.execute("SELECT count(*) FROM permissions").fetchone()[0] - bp)
        depths.append(a.execute(
            "SELECT coalesce(max(deep),0) FROM permissions WHERE user_id=%s", (subject,)
        ).fetchone()[0])
    return {
        "rewrites_per_hop": r, "d": d, "repeats": repeats,
        "insert_ms_median": round(statistics.median(times), 4),
        "insert_ms_max": round(max(times), 4),
        "derived_roles_median": statistics.median(roles_n),
        "derived_permissions_median": statistics.median(perms),
        "max_depth_observed": max(depths),
    }



def measure_cell(a, b: int, d: int, repeats: int) -> dict:
    times, roles, perms, depths = [], [], [], []
    for r in range(repeats + WARMUP):
        reset(a)
        tag = f"{b}x{d}r{r}_" + uuid.uuid4().hex[:4]
        install_model(a, b, d, tag)
        head = build_chain(a, d, tag)
        subject = f"subj-{tag}"
        a.execute("INSERT INTO users_per_pg_user(pg_user,user_id,tenant_id,user_attributes) "
                  "VALUES ('read_validation',%s,%s,'{}'::jsonb) ON CONFLICT DO NOTHING",
                  (subject, TENANT))
        before_r = a.execute("SELECT count(*) FROM roles").fetchone()[0]
        before_p = a.execute("SELECT count(*) FROM permissions").fetchone()[0]

        t0 = time.perf_counter()
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('users',%s,%s,'etapes',%s,%s)",
                  (subject, f"held_{tag}", head, TENANT))
        if r >= WARMUP:
            times.append((time.perf_counter() - t0) * 1000)
        roles.append(a.execute("SELECT count(*) FROM roles").fetchone()[0] - before_r)
        perms.append(a.execute("SELECT count(*) FROM permissions").fetchone()[0] - before_p)
        depths.append(a.execute(
            "SELECT coalesce(max(deep),0) FROM permissions WHERE user_id=%s", (subject,)
        ).fetchone()[0])
    return {
        "b": b, "d": d, "repeats": repeats,
        "insert_ms_median": round(statistics.median(times), 4),
        "insert_ms_min": round(min(times), 4),
        "insert_ms_max": round(max(times), 4),
        "derived_roles_median": statistics.median(roles),
        "derived_permissions_median": statistics.median(perms),
        "max_depth_observed": max(depths),
    }


def main() -> int:
    repeats = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    name = bootstrap()
    try:
        a = admin()
        report = {
            "started_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "postgres_version": a.execute("SELECT version()").fetchone()[0],
            "docker_image": subprocess.check_output(
                ["docker", "inspect", name, "--format", "{{.Image}}"], text=True).strip(),
            "d_max_in_implementation": 5,
            "protocol": (
                "one container, one session; per cell the model is rebuilt with b terminal "
                "permissions per hop and a chain of d structural hops, then one relation is "
                "inserted and the statement timed; the AFTER INSERT trigger runs derivation "
                "inside that statement"
            ),
            "cells": [],
        }
        grid = [(b, d) for d in D_LEVELS for b in B_LEVELS]
        random.Random(ORDER_SEED).shuffle(grid)
        report["cell_order"] = grid
        for b, d in grid:
                cell = measure_cell(a, b, d, repeats)
                log(f"b={b} d={d}: {cell['insert_ms_median']:>8.3f} ms  "
                    f"perms={cell['derived_permissions_median']:>4}  "
                    f"depth={cell['max_depth_observed']}")
                report["cells"].append(cell)
        report["branching_cells"] = []
        bgrid = [(r, d) for d in D_LEVELS for r in R_LEVELS]
        random.Random(ORDER_SEED + 1).shuffle(bgrid)
        report["branching_cell_order"] = bgrid
        for r, d in bgrid:
                cell = measure_branching(a, r, d, repeats)
                log(f"rewrites={r} d={d}: {cell['insert_ms_median']:>8.3f} ms  "
                    f"roles={cell['derived_roles_median']:>5}  "
                    f"perms={cell['derived_permissions_median']:>5}  "
                    f"depth={cell['max_depth_observed']}")
                report["branching_cells"].append(cell)
        out = ROOT / "Results" / "derivation-parameters"
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.json").write_text(json.dumps(report, indent=2))
        print(json.dumps({"cells": len(report["cells"]), "output": str(out)}, indent=2))
        return 0
    finally:
        subprocess.run(["docker", "rm", "--force", name], check=True,
                       stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    raise SystemExit(main())
