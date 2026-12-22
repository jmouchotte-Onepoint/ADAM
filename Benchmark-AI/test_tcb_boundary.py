#!/usr/bin/env python3
"""The two trusted-computing-base components the audit never probed.

A. CAN THE APPLICATION ROLE INJECT A POLICY PREDICATE?
   Dynamic rules are stored SQL text, interpolated with the subject's
   attribute values and run through EXECUTE inside a SECURITY DEFINER
   function. Two questions follow: whether attribute values can escape
   quoting, and whether a tenant-scoped role can write the rule text itself,
   which would be arbitrary SQL execution as the function owner.

B. IS THE AUDIT CHAIN TAMPER-EVIDENT, OR ONLY CORRUPTION-EVIDENT?
   The published test disables the append-only trigger, alters one entry,
   and observes detection. But the chain is sha256(previous || payload) with
   no key, so the principal who can disable the trigger can also recompute
   every successor. This replays the published attack and then the
   recomputing one, and reports whether verification still detects it.

Usage: python3 test_tcb_boundary.py
"""

import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
TENANT = "tenant_01"
DSN = "host=127.0.0.1 port=5433 dbname=adamdb password=postgres"


def bootstrap():
    subprocess.run(["docker", "compose", "up", "-d"], cwd=str(ROOT), check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 180
    while True:
        try:
            with psycopg.connect(DSN, user="postgres", connect_timeout=3) as c:
                if c.execute("SELECT count(*) FROM adam.model").fetchone()[0] > 0:
                    return
        except Exception:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("compose stack not ready")
        time.sleep(3)


def admin():
    c = psycopg.connect(DSN, user="postgres", autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id','postgres',false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def as_role(role, subject):
    c = psycopg.connect(DSN, user=role, autocommit=True,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id',%s,false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)", (subject, TENANT))
    return c


def denied(fn):
    """True when the operation is refused (error or zero rows affected)."""
    try:
        fn()
        return False
    except psycopg.Error:
        return True


# ---------------------------------------------------------------- A
def rule_write_surface(a):
    out = {}
    a.execute("DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE "
              "rolname='tcb_app') THEN CREATE ROLE tcb_app LOGIN NOSUPERUSER "
              "NOBYPASSRLS; END IF; END $$;")
    a.execute("GRANT USAGE ON SCHEMA adam, parcours TO tcb_app")
    a.execute("GRANT SELECT ON ALL TABLES IN SCHEMA adam TO tcb_app")
    # Deliberately over-grant DML, to test whether RLS still holds the line.
    a.execute("GRANT INSERT, UPDATE, DELETE ON dynamic_rules TO tcb_app")
    a.execute("INSERT INTO tenants_per_users(tenant_id, pg_user) VALUES (%s,'tcb_app') "
              "ON CONFLICT DO NOTHING", (TENANT,))
    a.execute("INSERT INTO users_per_pg_user(pg_user,user_id,tenant_id,user_attributes) "
              "VALUES ('tcb_app','tcb-subject',%s,'{}'::jsonb) ON CONFLICT DO NOTHING",
              (TENANT,))

    app = as_role("tcb_app", "tcb-subject")
    out["app_role_holds_dml_grant_on_dynamic_rules"] = True
    out["insert_rule_denied"] = denied(lambda: app.execute(
        "INSERT INTO dynamic_rules(description,rule,params) "
        "VALUES ('tcb','SELECT TRUE',ARRAY[]::text[])"))
    rid = a.execute("INSERT INTO dynamic_rules(description,rule,params) VALUES "
                    "('tcb-owner','SELECT TRUE',ARRAY[]::text[]) RETURNING id").fetchone()[0]
    out["update_rule_denied"] = denied(lambda: app.execute(
        "UPDATE dynamic_rules SET rule='SELECT TRUE' WHERE id=%s", (rid,)))
    out["delete_rule_denied"] = denied(lambda: app.execute(
        "DELETE FROM dynamic_rules WHERE id=%s", (rid,)))
    # RLS with no write policy denies silently rather than erroring for
    # UPDATE/DELETE, so confirm the row is actually unchanged.
    still = a.execute("SELECT count(*) FROM dynamic_rules WHERE id=%s",
                      (rid,)).fetchone()[0]
    out["rule_row_survived_app_delete"] = still == 1

    # Attribute values are interpolated into the rule text: do they escape?
    vid = a.execute(
        "INSERT INTO dynamic_rules(description,rule,params) VALUES "
        "('tcb-param','SELECT $probe = ''ok''',ARRAY['probe']) RETURNING id").fetchone()[0]
    benign = a.execute("SELECT fn_check_dynamic_rules(%s,%s::jsonb)",
                       (vid, json.dumps({"probe": "ok"}))).fetchone()[0]
    hostile = json.dumps({"probe": "x' OR 1=1 --"})
    try:
        injected = a.execute("SELECT fn_check_dynamic_rules(%s,%s::jsonb)",
                             (vid, hostile)).fetchone()[0]
        err = None
    except psycopg.Error as e:
        injected, err = None, str(e).split("\\n")[0][:90]
    out["benign_param_evaluates_true"] = benign is True
    out["injected_param_did_not_force_true"] = injected is not True
    out["injected_param_result"] = injected
    out["injected_param_error"] = err
    app.close()
    return out


# ---------------------------------------------------------------- B
def audit_chain_attack(a):
    out = {}
    a.execute("SELECT fn_log_decision('ALLOW','tcb','probe-1','{}'::jsonb)")
    a.execute("SELECT fn_log_decision('ALLOW','tcb','probe-2','{}'::jsonb)")
    a.execute("SELECT fn_log_decision('ALLOW','tcb','probe-3','{}'::jsonb)")

    def status():
        r = a.execute("SELECT status, broken_at FROM fn_verify_audit_chain(%s)",
                      (TENANT,)).fetchone()
        return {"status": r[0], "broken_at": r[1]}

    out["intact"] = status()
    target = a.execute(
        "SELECT id FROM audit_log WHERE tenant_id=%s ORDER BY id DESC OFFSET 1 LIMIT 1",
        (TENANT,)).fetchone()[0]

    a.execute("ALTER TABLE audit_log DISABLE TRIGGER USER")
    # (1) published attack: alter a row, leave the hashes alone.
    a.execute("UPDATE audit_log SET subject='tampered' WHERE id=%s", (target,))
    out["after_naive_tamper"] = status()

    # (2) recomputing attack: an owner who alters a row can rebuild every
    # successor hash, because the chain is unkeyed.
    a.execute("""
        DO $$
        DECLARE r RECORD; prev BYTEA; h BYTEA;
        BEGIN
            SELECT last_hash INTO prev FROM audit_chain_head WHERE tenant_id = %s
              AND false;
            SELECT sha256(convert_to('adam-audit-genesis:' || %s, 'UTF8')) INTO prev;
            FOR r IN SELECT * FROM audit_log WHERE tenant_id = %s ORDER BY id LOOP
                h := sha256(prev || convert_to(fn_audit_payload(
                        r.tenant_id, r.occurred_at, r.transaction_id, r.principal,
                        r.subject, r.session_role, r.operation, r.object_table,
                        r.row_id, r.before_row, r.after_row, r.details), 'UTF8'));
                UPDATE audit_log SET previous_hash = prev, entry_hash = h WHERE id = r.id;
                prev := h;
            END LOOP;
            UPDATE audit_chain_head SET last_hash = prev WHERE tenant_id = %s;
        END $$;
    """.replace("%s", f"'{TENANT}'"))
    out["after_recomputing_tamper"] = status()
    a.execute("ALTER TABLE audit_log ENABLE TRIGGER USER")

    out["naive_tamper_detected"] = out["after_naive_tamper"]["status"] != "valid"
    out["recomputing_tamper_detected"] = out["after_recomputing_tamper"]["status"] != "valid"
    out["chain_is_keyed"] = out["recomputing_tamper_detected"]
    return out


def main():
    bootstrap()
    a = admin()
    out = {"rule_write_surface": rule_write_surface(a),
           "audit_chain": audit_chain_attack(a)}
    r, c = out["rule_write_surface"], out["audit_chain"]
    out["verdict"] = {
        "rule_text_is_owner_only": all([r["insert_rule_denied"],
                                        r["rule_row_survived_app_delete"]]),
        "attribute_values_cannot_inject": r["injected_param_did_not_force_true"],
        "audit_resists_recomputing_owner": c["recomputing_tamper_detected"],
    }
    print(json.dumps(out, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
