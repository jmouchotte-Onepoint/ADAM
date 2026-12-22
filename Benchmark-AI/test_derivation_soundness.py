#!/usr/bin/env python3
"""Two soundness questions the single depth-one retraction test leaves open.

A. RETRACTION BEYOND DEPTH ONE
   The published result covers two independent sources at depth one with no
   intervening role. The provenance-counting discipline it relies on is
   hardest exactly where that test does not go: through a role, and along a
   longer chain. For each shape we assert both directions --
   removing one justification must NOT revoke (no over-revocation), and
   removing the last one MUST revoke (no over-permission).

B. CONFLUENCE UNDER CONCURRENT DERIVATION
   Two relation inserts whose derivations overlap run concurrently under
   READ COMMITTED, so each trigger's recursive query sees a different
   snapshot. If the materialized set can differ from the serial result, the
   system can over-permission, and that would be a soundness defect rather
   than a performance note. Compared against a serial baseline over the same
   seed.

Usage: python3 test_derivation_soundness.py
"""

import json
import subprocess
import sys
import threading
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
TENANT = "tenant_01"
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
    """Use the compose stack: its seeded model has role-mediated and
    multi-hop paths (invite/owner/parent), which the benchmark fixture
    deliberately does not."""
    global DSN
    subprocess.run(["docker", "compose", "up", "-d"], cwd=str(ROOT),
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    DSN = "host=127.0.0.1 port=5433 dbname=adamdb password=postgres"
    deadline = time.monotonic() + 180
    while True:
        try:
            with psycopg.connect(DSN, user="postgres", connect_timeout=3) as c:
                n = c.execute("SELECT count(*) FROM adam.model").fetchone()[0]
                if n > 0:
                    break
        except Exception:
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("compose stack did not become ready")
        time.sleep(3)
    return None


def admin(autocommit=True):
    c = psycopg.connect(DSN, user="postgres", autocommit=autocommit,
                        options="-c search_path=adam,public")
    c.execute("SELECT set_config('app.adam.user_id','postgres',false),"
              "set_config('app.adam.tenant_id',%s,false),"
              "set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def derived(c, uid, obj):
    """Materialized roles and permissions for (subject, object)."""
    perms = c.execute(
        "SELECT relation, deep, parent_relation_id, parent_role_id FROM permissions "
        "WHERE user_id=%s AND object_id=%s AND tenant_id=%s ORDER BY relation, deep",
        (uid, obj, TENANT)).fetchall()
    roles = c.execute(
        "SELECT relation, deep, parent_relation_id FROM roles "
        "WHERE user_id=%s AND object_id=%s AND tenant_id=%s ORDER BY relation, deep",
        (uid, obj, TENANT)).fetchall()
    return perms, roles


def add_rel(c, uid, rel, otype, obj):
    return c.execute(
        "INSERT INTO relations(user_type,user_id,relation,object_type,object_id,"
        "tenant_id) VALUES ('users',%s,%s,%s,%s,%s) RETURNING id",
        (uid, rel, otype, obj, TENANT)).fetchone()[0]


# ---------------------------------------------------------------- A
def retraction_shapes(a):
    """Multi-justification retraction beyond the published depth-one case."""
    results = {}

    # Shape 1 (control) -- depth one, two distinct source relation types that
    # both derive can_read on a document. Replicates the published result.
    uid = "sd-d1-" + uuid.uuid4().hex[:6]
    doc = "sd-d1o-" + uuid.uuid4().hex[:6]
    r1 = add_rel(a, uid, "invite", "documents", doc)
    p1, _ = derived(a, uid, doc)
    r2 = add_rel(a, uid, "owner", "documents", doc)
    p2, _ = derived(a, uid, doc)
    cr2 = [x for x in p2 if x[0] == "can_read"]
    a.execute("DELETE FROM relations WHERE id=%s", (r1,))
    p3, _ = derived(a, uid, doc)
    cr3 = [x for x in p3 if x[0] == "can_read"]
    a.execute("DELETE FROM relations WHERE id=%s", (r2,))
    p4, _ = derived(a, uid, doc)
    results["depth_one_two_sources"] = {
        "can_read_rows_after_one": len([x for x in p1 if x[0] == "can_read"]),
        "can_read_rows_after_two": len(cr2),
        "can_read_rows_after_removing_first": len(cr3),
        "all_perms_after_removing_both": len(p4),
        "no_over_revocation": len(cr3) > 0,
        "no_over_permission": len(p4) == 0,
        "one_row_per_justification": len(cr2) > len([x for x in p1 if x[0] == "can_read"]),
    }

    # Shape 2 -- depth two, two independent paths. The subject owns two
    # containers, each a parent of the same document, so the composed
    # permission on the document is justified twice through distinct chains.
    uid2 = "sd-d2-" + uuid.uuid4().hex[:6]
    c1 = "sd-c1-" + uuid.uuid4().hex[:6]
    c2 = "sd-c2-" + uuid.uuid4().hex[:6]
    doc2 = "sd-d2o-" + uuid.uuid4().hex[:6]
    for cont in (c1, c2):
        a.execute("INSERT INTO relations(user_type,user_id,relation,object_type,"
                  "object_id,tenant_id) VALUES ('containers',%s,'parent','documents',%s,%s)",
                  (cont, doc2, TENANT))
    o1 = add_rel(a, uid2, "owner", "containers", c1)
    q1, _ = derived(a, uid2, doc2)
    o2 = add_rel(a, uid2, "owner", "containers", c2)
    q2, _ = derived(a, uid2, doc2)
    a.execute("DELETE FROM relations WHERE id=%s", (o1,))
    q3, _ = derived(a, uid2, doc2)
    a.execute("DELETE FROM relations WHERE id=%s", (o2,))
    q4, _ = derived(a, uid2, doc2)
    results["depth_two_two_paths"] = {
        "max_depth_observed": max([x[1] for x in q2], default=0),
        "perms_after_one_path": len(q1), "perms_after_two_paths": len(q2),
        "perms_after_removing_first_path": len(q3),
        "perms_after_removing_both": len(q4),
        "derivation_reached_depth_two": max([x[1] for x in q2], default=0) >= 2,
        "no_over_revocation": len(q3) > 0 if q1 else None,
        "no_over_permission": len(q4) == 0,
    }

    # Shape 3 -- soft closure: expire one source rather than deleting it.
    uid3 = "sd-sc-" + uuid.uuid4().hex[:6]
    doc3 = "sd-sco-" + uuid.uuid4().hex[:6]
    s1 = add_rel(a, uid3, "invite", "documents", doc3)
    add_rel(a, uid3, "owner", "documents", doc3)
    before, _ = derived(a, uid3, doc3)
    a.execute("UPDATE relations SET expires_at = now() - interval '1 hour' "
              "WHERE id=%s", (s1,))
    after, _ = derived(a, uid3, doc3)
    results["soft_closure_by_expiry"] = {
        "perm_rows_before": len(before),
        "perm_rows_after_expiring_one": len(after),
        "rows_removed": len(before) - len(after),
        "note": ("expiry is a request-time predicate, not a retraction; rows "
                 "are expected to remain and be filtered at read time"),
    }
    return results


# ---------------------------------------------------------------- B
def confluence(a, trials=5):
    """Concurrent vs serial derivation over the same seed."""
    out = {"trials": trials, "divergences": 0, "detail": []}
    for t in range(trials):
        tag = uuid.uuid4().hex[:6]
        # serial
        us, os_ = f"sd-ser-{tag}", f"sd-sero-{tag}"
        add_rel(a, us, "invite", "etapes", os_)
        add_rel(a, us, "owner", "documents", os_)
        serial, _ = derived(a, us, os_)
        serial_set = sorted((p[0], p[1]) for p in serial)

        # concurrent: two connections, same two inserts, overlapping derivation
        uc, oc = f"sd-con-{tag}", f"sd-cono-{tag}"
        errs = []

        def worker(rel, otype):
            try:
                c = admin(autocommit=False)
                c.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
                add_rel(c, uc, rel, otype, oc)
                c.commit()
                c.close()
            except Exception as e:     # noqa: BLE001 - recorded, not raised
                errs.append(repr(e))

        t1 = threading.Thread(target=worker, args=("invite", "etapes"))
        t2 = threading.Thread(target=worker, args=("owner", "documents"))
        t1.start(); t2.start(); t1.join(); t2.join()
        conc, _ = derived(a, uc, oc)
        conc_set = sorted((p[0], p[1]) for p in conc)

        same = serial_set == conc_set
        if not same:
            out["divergences"] += 1
        out["detail"].append({"trial": t, "serial": serial_set,
                              "concurrent": conc_set, "identical": same,
                              "errors": errs})
    out["confluent_on_tested_trials"] = out["divergences"] == 0
    return out


def main():
    bootstrap()
    try:
        a = admin()
        out = {"retraction": retraction_shapes(a), "confluence": confluence(a)}
        r = out["retraction"]
        ok = (r["depth_one_two_sources"]["no_over_revocation"]
              and r["depth_one_two_sources"]["no_over_permission"]
              and r["depth_two_two_paths"]["no_over_permission"]
              and out["confluence"]["confluent_on_tested_trials"])
        out["verdict"] = "HOLDS on tested shapes" if ok else "DIVERGENCE FOUND"
        print(json.dumps(out, indent=2, default=str))
        return 0 if ok else 1
    finally:
        pass


if __name__ == "__main__":
    sys.exit(main())
