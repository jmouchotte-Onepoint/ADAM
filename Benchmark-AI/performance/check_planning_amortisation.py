#!/usr/bin/env python3
"""Is the reported planning cost paid per statement, or amortised by plan reuse?

Table 7 reports, for the derived policy, 0.252 ms execution + 0.992 ms
planning = 1.244 ms of server work, alongside an uninstrumented client wall
time of 0.551 ms. Those cannot both be per-statement costs. This checks
which is wrong by measuring the same read three ways on one connection:

  explain   EXPLAIN ANALYZE, unprepared  -- what Table 7 measured
  simple    plain query, no server-side prepare
  prepared  plain query after the driver promotes it to a prepared statement

and by reading pg_stat_statements, which reports plan and execution time
separately for the real path rather than for the instrumented one.

Usage: python3 check_planning_amortisation.py
"""

import json
import statistics
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[2]
TENANT, USER = "tenantA", "nurse"
DSN = ""


def bootstrap():
    """Dedicated container with pg_stat_statements enabled."""
    global DSN
    name = "adam-plan-" + uuid.uuid4().hex[:10]
    subprocess.run([
        "docker", "run", "--detach", "--name", name, "--cpus=1", "--memory=1g",
        "--publish", "127.0.0.1::5432",
        "--env", "POSTGRES_HOST_AUTH_METHOD=trust", "--env", "POSTGRES_DB=validation",
        "postgres:18.6", "-c", "shared_preload_libraries=pg_stat_statements",
        "-c", "pg_stat_statements.track=all",
        "-c", "compute_query_id=on",
        "-c", "pg_stat_statements.track_planning=on",
    ], check=True, stdout=subprocess.DEVNULL)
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

    bench = ROOT / "Benchmark-AI"
    import xml.etree.ElementTree as ET

    def sql_files(cl):
        out = []
        for node in ET.parse(cl).getroot():
            if node.tag.endswith("include"):
                out.extend(sql_files((cl.parent / node.attrib["file"]).resolve()))
            elif node.tag.endswith("changeSet"):
                out.extend((cl.parent / c.attrib["path"]).resolve()
                           for c in node if c.tag.endswith("sqlFile"))
        return out

    with psycopg.connect(DSN, user="postgres", autocommit=True) as a:
        a.execute("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        a.execute("CREATE SCHEMA adam; SET search_path TO adam, public")
        for p in sql_files(bench / "sql/changelog.xml"):
            a.execute(p.read_text())
        a.execute((bench / "sql/fixture.sql").read_text())
        a.execute((ROOT / "ADAM/4_INSERT/INSERT-RLS-POLICY.sql").read_text())
    return name


def conn(user, prepare_threshold=None):
    c = psycopg.connect(DSN, user=user, autocommit=True,
                        options="-c search_path=adam,public",
                        prepare_threshold=prepare_threshold)
    c.execute("SELECT set_config('app.adam.user_id',%s,false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)",
              (USER if user != "postgres" else "postgres", TENANT))
    return c


def seed(a, n=300):
    ids = []
    for _ in range(n):
        rid = "pl-" + uuid.uuid4().hex[:10]
        ids.append(rid)
        a.execute("INSERT INTO protected_records(id,tenant_id,consent,value) "
                  "VALUES (%s,%s,TRUE,0)", (rid, TENANT))
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('users',%s,'assigned','etapes',%s,%s)",
                  (USER, rid, TENANT))
    a.execute("ANALYZE")
    return ids


def med(v):
    return round(statistics.median(v), 4)


def main():
    name = bootstrap()
    try:
        a = conn("postgres")
        ids = seed(a)
        q = "SELECT id, value FROM protected_records WHERE id = %s"
        out = {"n_per_mode": 200, "container_limits": "1 CPU, 1 GiB"}

        # (1) EXPLAIN ANALYZE, unprepared -- the Table 7 instrument
        c = conn("read_validation", prepare_threshold=None)
        eq = f"EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) {q}"
        ex, pl = [], []
        for i in range(220):
            r = c.execute(eq, (ids[i % len(ids)],)).fetchone()[0][0]
            if i >= 20:
                ex.append(r["Execution Time"]); pl.append(r["Planning Time"])
        out["explain_unprepared"] = {"exec_p50": med(ex), "plan_p50": med(pl),
                                     "server_total_p50": round(med(ex) + med(pl), 4)}
        c.close()

        # (2) plain query, prepare disabled -> plan built every statement
        c = conn("read_validation", prepare_threshold=None)
        a.execute("SELECT pg_stat_statements_reset()")
        for i in range(220):
            c.execute(q, (ids[i % len(ids)],)).fetchone()
        row = a.execute(
            "SELECT calls, total_plan_time/calls, total_exec_time/calls "
            "FROM pg_stat_statements WHERE query LIKE '%protected_records%' "
            "AND query NOT LIKE '%EXPLAIN%' ORDER BY calls DESC LIMIT 1").fetchone()
        out["simple_unprepared"] = {
            "calls": row[0] if row else None,
            "plan_ms_per_call": round(row[1], 4) if row else None,
            "exec_ms_per_call": round(row[2], 4) if row else None}
        c.close()

        # (3) plain query, driver promotes to a prepared statement
        c = conn("read_validation", prepare_threshold=5)
        a.execute("SELECT pg_stat_statements_reset()")
        for i in range(220):
            c.execute(q, (ids[i % len(ids)],)).fetchone()
        row = a.execute(
            "SELECT calls, total_plan_time/calls, total_exec_time/calls "
            "FROM pg_stat_statements WHERE query LIKE '%protected_records%' "
            "AND query NOT LIKE '%EXPLAIN%' ORDER BY calls DESC LIMIT 1").fetchone()
        out["prepared"] = {
            "calls": row[0] if row else None,
            "plan_ms_per_call": round(row[1], 4) if row else None,
            "exec_ms_per_call": round(row[2], 4) if row else None}
        c.close()

        sp = out["simple_unprepared"]["plan_ms_per_call"]
        pp = out["prepared"]["plan_ms_per_call"]
        ep = out["explain_unprepared"]["plan_p50"]
        out["findings"] = {
            "explain_reports_planning_ms": ep,
            "real_unprepared_planning_ms": sp,
            "real_prepared_planning_ms": pp,
            "explain_inflates_planning_by": round(ep / sp, 2) if sp else None,
            "plan_reuse_amortises_planning_by": round(sp / pp, 2) if pp else None,
            "planning_dominates_unprepared": (sp or 0) > (out["simple_unprepared"]["exec_ms_per_call"] or 0),
            "planning_dominates_prepared": (pp or 0) > (out["prepared"]["exec_ms_per_call"] or 0),
        }
        print(json.dumps(out, indent=2))
        return 0
    finally:
        subprocess.run(["docker", "rm", "-f", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
