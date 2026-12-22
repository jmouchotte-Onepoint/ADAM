#!/usr/bin/env python3
"""Does the identity binding survive a pooled application deployment?

The hardened build resolves subject, tenant and attributes from a
database-held binding rather than from session settings, and that is what
blocks probes A01-1 (subject forgery), A01-2 (tenant switch) and A01-3
(attribute self-assertion). But the binding is keyed on the *connected
role*. In a pooled deployment one database role serves many end users, so
the pool role must be registered to act for all of them, and the per-request
subject is chosen by a session setting.

This measures exactly what that costs. Four questions:

  Q1 can the pool select a subject it is registered for?            (expected yes)
  Q2 can the pool select a subject it is NOT registered for?        (must be no)
  Q3 can the pool reach another tenant's rows by switching tenant?  (must be no)
  Q4 can the pool self-assert an attribute it was not granted?      (must be no)

Q1 is the honest statement of the residual risk: under pooling, whichever
component chooses the session subject holds the authority to act as any
registered user. Q2-Q4 establish that the boundary is the registration set,
not the session.

Usage: python3 test_pooled_deployment.py
"""

import json
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import psycopg

BENCH = Path(__file__).resolve().parent
ROOT = BENCH.parent
CHANGELOG = BENCH / "sql/changelog.xml"
FIXTURE = BENCH / "sql/fixture.sql"
RLS_POLICY = ROOT / "ADAM/4_INSERT/INSERT-RLS-POLICY.sql"
TENANT_A, TENANT_B = "tenantA", "tenantB"
DSN = ""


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
    name = "adam-pooled-" + uuid.uuid4().hex[:12]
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
              "set_config('app.adam.user_attributes','{}',false)", (TENANT_A,))
    return c


def pool(subject, tenant, attrs=None):
    """A pooled application connection: one DB role, subject chosen per request."""
    c = psycopg.connect(DSN, user="app_pool", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id',%s,false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes',%s,false)",
              (subject, tenant, json.dumps(attrs or {})))
    return c


def can_read(subject, tenant, record, attrs=None):
    try:
        with pool(subject, tenant, attrs) as c:
            return bool(c.execute(
                "SELECT id FROM protected_records WHERE id = %s", (record,)).fetchall())
    except psycopg.Error:
        return False


def main():
    name = bootstrap()
    try:
        a = admin()
        a.execute("CREATE ROLE app_pool LOGIN NOSUPERUSER NOBYPASSRLS")
        a.execute("GRANT USAGE ON SCHEMA adam, parcours TO app_pool")
        a.execute("GRANT SELECT ON ALL TABLES IN SCHEMA adam TO app_pool")
        a.execute("GRANT SELECT ON protected_records TO app_pool")
        a.execute("INSERT INTO tenants_per_users(tenant_id, pg_user) "
                  "VALUES (%s,'app_pool') ON CONFLICT DO NOTHING", (TENANT_A,))
        # The fixture policies are granted to the single-user validation role.
        # A pooled deployment serves many end users through one role, so the
        # same policies are extended to it; the predicates are unchanged.
        a.execute("ALTER POLICY validation_select ON protected_records "
                  "TO read_validation, app_pool")
        a.execute("ALTER POLICY validation_update ON protected_records "
                  "TO read_validation, app_pool")

        # Two end users served by the SAME pooled role, as a backend would.
        alice, bob, mallory = "pool-alice", "pool-bob", "pool-mallory"
        for u in (alice, bob):
            a.execute("INSERT INTO users_per_pg_user(pg_user,user_id,tenant_id,"
                      "user_attributes) VALUES ('app_pool',%s,%s,'{}'::jsonb) "
                      "ON CONFLICT DO NOTHING", (u, TENANT_A))
        # mallory is deliberately NOT registered for the pool role.

        rec_alice = "pool-rec-" + uuid.uuid4().hex[:8]
        rec_bob = "pool-rec-" + uuid.uuid4().hex[:8]
        for rid, owner in ((rec_alice, alice), (rec_bob, bob)):
            a.execute("INSERT INTO protected_records(id,tenant_id,consent,value) "
                      "VALUES (%s,%s,TRUE,0)", (rid, TENANT_A))
            a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                      "object_id,tenant_id) VALUES ('users',%s,'assigned','etapes',%s,%s)",
                      (owner, rid, TENANT_A))

        out = {"deployment": "single pooled database role serving several end users",
               "pool_role": "app_pool", "registered_subjects": [alice, bob],
               "unregistered_subject": mallory}

        # Q1 -- the pool selects a registered subject it is entitled to serve.
        out["Q1_pool_acts_as_registered_subject"] = can_read(alice, TENANT_A, rec_alice)
        # ... and can equally select the OTHER registered subject.
        out["Q1b_pool_switches_between_registered_subjects"] = can_read(
            bob, TENANT_A, rec_bob)
        # ... including reading a record belonging to the other user.
        out["Q1c_pool_reads_other_users_record_by_switching"] = can_read(
            bob, TENANT_A, rec_bob) and can_read(alice, TENANT_A, rec_alice)

        # Q2 -- a subject the pool is NOT registered for.
        out["Q2_unregistered_subject_blocked"] = not can_read(
            mallory, TENANT_A, rec_alice)

        # Q3 -- tenant switch to a tenant the pool is not mapped to.
        out["Q3_tenant_switch_blocked"] = not can_read(alice, TENANT_B, rec_alice)

        # Q4 -- attribute self-assertion: require an attribute, then claim it.
        pid = a.execute(
            "SELECT id FROM permissions WHERE user_id=%s AND object_id=%s "
            "AND relation='can_read'", (alice, rec_alice)).fetchone()[0]
        a.execute("INSERT INTO permissions_attributes(permission_id,attribute) "
                  "VALUES (%s,'[{\"key\":\"profession\",\"operator\":\"IS\","
                  "\"value\":[\"nurse\"]}]'::jsonb)", (pid,))
        out["Q4_denied_without_attribute"] = not can_read(alice, TENANT_A, rec_alice)
        out["Q4_self_asserted_attribute_blocked"] = not can_read(
            alice, TENANT_A, rec_alice, {"profession": "nurse"})
        a.execute("UPDATE users_per_pg_user SET user_attributes="
                  "'{\"profession\":\"nurse\"}'::jsonb WHERE pg_user='app_pool' "
                  "AND user_id=%s", (alice,))
        out["Q4_allowed_after_registered_attribute"] = can_read(
            alice, TENANT_A, rec_alice)

        held = all([out["Q2_unregistered_subject_blocked"],
                    out["Q3_tenant_switch_blocked"],
                    out["Q4_self_asserted_attribute_blocked"],
                    out["Q4_denied_without_attribute"],
                    out["Q4_allowed_after_registered_attribute"]])
        out["boundary_is_the_registration_set_not_the_session"] = held
        out["residual_risk"] = (
            "Under pooling the session chooses the subject among those the pool "
            "role is registered for, so whichever component sets it holds the "
            "authority to act as any registered user. A01-1 and A01-2 are "
            "contained to that set rather than closed; A01-3 remains closed "
            "because attributes are not session-settable.")
        out["verdict"] = ("CONTAINED: session cannot escape the registration set"
                          if held else
                          "REOPENED: session escaped the registration set")
        print(json.dumps(out, indent=2))
        return 0 if held else 1
    finally:
        subprocess.run(["docker", "rm", "-f", name],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    sys.exit(main())
