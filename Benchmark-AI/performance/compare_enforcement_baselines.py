#!/usr/bin/env python3
"""Absolute cost of in-database enforcement: three policies, one session.

Review question: the paper compares ADAM only against its own unhardened
variant, so the absolute cost of enforcement is unquantified. This measures
the same single-record read under three enforcement regimes, on the same
seeded data, in one session, on one allocation:

  none    no row-level security at all (upper bound on achievable speed)
  static  a hand-written tenant-scoped policy, the kind a virtual-private-
          database or predicated-grant deployment would write
  adam    the lifecycle-derived policy evaluated in the paper

Planning time is reported alongside execution time, because row-security
predicates are expanded at planning time and the paper's central finding is
a plan-shape effect.

Usage: ADAM_VALIDATION_DSN=postgresql://localhost:5433/adamdb \
       python3 compare_enforcement_baselines.py [seeds] [repeats] [measured]
"""

import json
import os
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

DSN = ""           # set by bootstrap()
TENANT = "tenantA"
USER = "nurse"
WARMUP = 20


def sql_files(changelog: Path) -> list[Path]:
    files: list[Path] = []
    for node in ET.parse(changelog).getroot():
        if node.tag.endswith("include"):
            files.extend(sql_files((changelog.parent / node.attrib["file"]).resolve()))
        elif node.tag.endswith("changeSet"):
            files.extend((changelog.parent / c.attrib["path"]).resolve()
                         for c in node if c.tag.endswith("sqlFile"))
    return files


def bootstrap():
    """Clean container, same image and limits as the main benchmark harness."""
    global DSN
    name = "adam-baseline-" + uuid.uuid4().hex[:12]
    subprocess.run([
        "docker", "run", "--detach", "--name", name, "--cpus=1", "--memory=1g",
        "--publish", "127.0.0.1::5432",
        "--env", "POSTGRES_HOST_AUTH_METHOD=trust", "--env", "POSTGRES_DB=validation",
        "postgres:18.6",
    ], check=True, stdout=subprocess.DEVNULL)
    port = subprocess.check_output(
        ["docker", "port", name, "5432/tcp"], text=True).strip().split(":")[-1]
    DSN = f"host=127.0.0.1 port={port} dbname=validation"
    deadline = time.monotonic() + 90
    while subprocess.run(["docker", "exec", name, "pg_isready", "-h", "127.0.0.1",
                          "-U", "postgres", "-d", "validation"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        if time.monotonic() > deadline:
            raise TimeoutError("PostgreSQL did not become ready")
        time.sleep(0.5)
    files = sql_files(CHANGELOG)
    with psycopg.connect(DSN, user="postgres", autocommit=True) as a:
        a.execute("CREATE SCHEMA adam; SET search_path TO adam, public")
        for p in files:
            a.execute(p.read_text())
        a.execute(FIXTURE.read_text())
        a.execute(RLS_POLICY.read_text())
    return name


def admin(autocommit=True):
    c = psycopg.connect(DSN, user="postgres",
                        autocommit=autocommit, options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id','postgres',false),"
              "       set_config('app.adam.tenant_id',%s,false),"
              "       set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def app():
    c = psycopg.connect(DSN, user="read_validation", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id',%s,false),"
              "       set_config('app.adam.tenant_id',%s,false),"
              "       set_config('app.adam.user_attributes','{}',false)", (USER, TENANT))
    return c


def nearest_rank(v, pct):
    s = sorted(v)
    import math
    k = int(math.ceil(pct / 100.0 * len(s)))
    return s[max(k - 1, 0)]


def seed(a, n):
    """n source relations for USER, each with a protected row in all three tables."""
    ids = []
    for i in range(n):
        rid = f"bl-{uuid.uuid4().hex[:10]}"
        ids.append(rid)
        a.execute("INSERT INTO none_records(id,tenant_id,consent,value) "
                  "VALUES (%s,%s,TRUE,0)", (rid, TENANT))
        a.execute("INSERT INTO protected_records(id,tenant_id,consent,value) "
                  "VALUES (%s,%s,TRUE,0)", (rid, TENANT))
        a.execute("INSERT INTO static_records(id,tenant_id,consent,value) "
                  "VALUES (%s,%s,TRUE,0)", (rid, TENANT))
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('users',%s,'assigned','etapes',%s,%s)",
                  (USER, rid, TENANT))
    return ids


def setup_static(a):
    """Comparison tables: same schema, same shape, differing only in policy.

    The unprotected table is created alongside the others rather than reusing
    parcours.etapes, so namespace resolution and plan-cache behaviour are held
    constant and the only variable is the policy itself.
    """
    a.execute("DROP TABLE IF EXISTS none_records CASCADE")
    a.execute("CREATE TABLE none_records (LIKE parcours.etapes INCLUDING ALL)")
    a.execute("GRANT SELECT ON none_records TO read_validation")
    a.execute("DROP TABLE IF EXISTS static_records CASCADE")
    a.execute("CREATE TABLE static_records (LIKE parcours.etapes INCLUDING ALL)")
    a.execute("ALTER TABLE static_records ENABLE ROW LEVEL SECURITY")
    a.execute("ALTER TABLE static_records FORCE ROW LEVEL SECURITY")
    a.execute("CREATE POLICY static_select ON static_records FOR SELECT "
              "TO read_validation USING ("
              "  tenant_id = (SELECT get_current_tenant_id()) AND consent)")
    a.execute("GRANT SELECT ON static_records TO read_validation")


def measure(c, table, ids, repeats, measured, offset=0):
    """Execution and planning from EXPLAIN, plus uninstrumented client wall time.

    The plain query is timed separately because EXPLAIN ANALYZE adds per-node
    instrumentation whose overhead grows with plan size, which would bias the
    comparison against the larger derived-policy plan.
    """
    ex, pl, wall = [], [], []
    q = f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " \
        f"SELECT id, value FROM {table} WHERE id = %s"
    plain = f"SELECT id, value FROM {table} WHERE id = %s"
    for i in range(WARMUP):
        c.execute(q, (ids[(i + offset) % len(ids)],)).fetchone()
        c.execute(plain, (ids[(i + offset) % len(ids)],)).fetchone()
    for _ in range(repeats):
        for i in range(measured):
            rid = ids[(i + offset) % len(ids)]
            row = c.execute(q, (rid,)).fetchone()[0][0]
            ex.append(row["Execution Time"])
            pl.append(row["Planning Time"])
            t0 = time.perf_counter_ns()
            c.execute(plain, (rid,)).fetchone()
            wall.append((time.perf_counter_ns() - t0) / 1e6)
    return ex, pl, wall


def summarize(ex, pl, wall):
    return {
        "n": len(ex),
        "wall_p50": round(nearest_rank(wall, 50), 4),
        "wall_p95": round(nearest_rank(wall, 95), 4),
        "wall_mean": round(statistics.fmean(wall), 4),
        "wall_stdev": round(statistics.pstdev(wall), 4),
        "exec_p50": round(nearest_rank(ex, 50), 4),
        "exec_p95": round(nearest_rank(ex, 95), 4),
        "exec_p99": round(nearest_rank(ex, 99), 4),
        "exec_mean": round(statistics.fmean(ex), 4),
        "exec_stdev": round(statistics.pstdev(ex), 4),
        "plan_p50": round(nearest_rank(pl, 50), 4),
        "plan_p95": round(nearest_rank(pl, 95), 4),
        "plan_stdev": round(statistics.pstdev(pl), 4),
        "total_p50": round(nearest_rank(ex, 50) + nearest_rank(pl, 50), 4),
    }


def main():
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 1000
    repeats = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    measured = int(sys.argv[3]) if len(sys.argv) > 3 else 100

    container = bootstrap()
    try:
        a = admin()
        setup_static(a)
        ids = seed(a, seeds)
        a.execute("ANALYZE")

        c = app()
        out = {"seeds": seeds, "repeats": repeats, "measured_per_repeat": measured,
               "warmup": WARMUP, "container_limits": "1 CPU, 1 GiB",
               "measurement": "EXPLAIN ANALYZE (execution, planning) plus uninstrumented client wall time; regime order counterbalanced",
               "server_version": a.execute("SHOW server_version").fetchone()[0],
               "regimes": {}}

        REGIMES = {"none": "none_records",
                   "static": "static_records",
                   "adam": "protected_records"}
        # Counterbalanced: every regime is measured in every position of the
        # sequence, so first-measured parse/plan-cache warm-up cannot be
        # confounded with the regime itself.
        ORDERS = [["none", "static", "adam"],
                  ["static", "adam", "none"],
                  ["adam", "none", "static"]]
        acc = {k: {"ex": [], "pl": [], "wall": []} for k in REGIMES}
        for block, order in enumerate(ORDERS):
            for label in order:
                ex, pl, wall = measure(c, REGIMES[label], ids, repeats, measured,
                                       offset=block * measured)
                acc[label]["ex"] += ex
                acc[label]["pl"] += pl
                acc[label]["wall"] += wall
        out["order_blocks"] = ORDERS
        for label in REGIMES:
            out["regimes"][label] = summarize(acc[label]["ex"], acc[label]["pl"],
                                              acc[label]["wall"])

        base = out["regimes"]["none"]
        for label in ("static", "adam"):
            r = out["regimes"][label]
            r["exec_factor_vs_none"] = round(r["exec_p50"] / base["exec_p50"], 2)
            r["wall_factor_vs_none"] = round(r["wall_p50"] / base["wall_p50"], 2)
            r["total_factor_vs_none"] = round(r["total_p50"] / base["total_p50"], 2)
        out["regimes"]["adam"]["exec_factor_vs_static"] = round(
            out["regimes"]["adam"]["exec_p50"] / out["regimes"]["static"]["exec_p50"], 2)
        out["regimes"]["adam"]["wall_factor_vs_static"] = round(
            out["regimes"]["adam"]["wall_p50"] / out["regimes"]["static"]["wall_p50"], 2)

        print(json.dumps(out, indent=2))
        return 0
    finally:
        subprocess.run(["docker", "rm", "-f", container],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
