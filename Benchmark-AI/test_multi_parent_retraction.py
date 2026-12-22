#!/usr/bin/env python3
"""Retraction of a permission that has two independent justifications.

Review question: a permission p is derivable from source relations r1 and r2
independently. After both exist, deleting r1 must NOT revoke p, because r2
still justifies it; deleting both must revoke it. The classic failure modes
are over-revocation (p disappears while r2 survives) and over-permission
(p survives with no justifying source).

The model seeded in ADAM/ gives a natural instance: for user_type=users and
object_type=documents, both `invite` and `owner` derive the permission
`can_read`.

Run:  python3 test_multi_parent_retraction.py
"""

import json
import os
import sys
import uuid

import psycopg

DSN = os.environ.get("ADAM_VALIDATION_DSN", "postgresql://localhost:5433/adamdb")
TENANT = "tenant_01"


def admin():
    c = psycopg.connect(DSN, user="postgres", password="postgres",
                        autocommit=True, options="-c search_path=adam,public")
    c.execute(
        "SELECT set_config('app.adam.user_id','postgres',false),"
        "       set_config('app.adam.tenant_id',%s,false),"
        "       set_config('app.adam.user_attributes','{}',false)", (TENANT,))
    return c


def perms(c, user_id, obj_id):
    """Every materialized can_read permission for (user, object), with its lineage."""
    return c.execute(
        "SELECT id, parent_relation_id, parent_role_id, ancestor_relation_id, deep "
        "FROM permissions WHERE user_id=%s AND object_id=%s AND relation='can_read' "
        "AND tenant_id=%s ORDER BY deep, id", (user_id, obj_id, TENANT)).fetchall()


def main():
    c = admin()
    uid = "mp-user-" + uuid.uuid4().hex[:8]
    doc = "mp-doc-" + uuid.uuid4().hex[:8]
    out = {"user": uid, "object": doc}

    # Two independent source relations, each of which derives can_read.
    r1 = c.execute(
        "INSERT INTO relations(user_type,user_id,relation,object_type,object_id,tenant_id) "
        "VALUES ('users',%s,'invite','documents',%s,%s) RETURNING id",
        (uid, doc, TENANT)).fetchone()[0]
    after_r1 = perms(c, uid, doc)

    r2 = c.execute(
        "INSERT INTO relations(user_type,user_id,relation,object_type,object_id,tenant_id) "
        "VALUES ('users',%s,'owner','documents',%s,%s) RETURNING id",
        (uid, doc, TENANT)).fetchone()[0]
    after_r2 = perms(c, uid, doc)

    out["r1_invite"] = str(r1)
    out["r2_owner"] = str(r2)
    out["permissions_after_r1"] = len(after_r1)
    out["permissions_after_both"] = len(after_r2)
    out["lineage_after_both"] = [
        {"permission": str(p[0]), "parent_relation": str(p[1]) if p[1] else None}
        for p in after_r2
    ]

    # Delete the first justification only. The second still holds.
    c.execute("DELETE FROM relations WHERE id=%s", (r1,))
    after_del_r1 = perms(c, uid, doc)
    out["permissions_after_deleting_r1"] = len(after_del_r1)
    out["surviving_parent_relations"] = [
        str(p[1]) if p[1] else None for p in after_del_r1]
    out["r2_still_present"] = bool(
        c.execute("SELECT 1 FROM relations WHERE id=%s", (r2,)).fetchall())

    # Delete the remaining justification. Nothing should survive.
    c.execute("DELETE FROM relations WHERE id=%s", (r2,))
    after_del_both = perms(c, uid, doc)
    out["permissions_after_deleting_both"] = len(after_del_both)

    # Verdict
    survives_partial = out["permissions_after_deleting_r1"] > 0
    revoked_fully = out["permissions_after_deleting_both"] == 0
    distinct_rows = out["permissions_after_both"] > out["permissions_after_r1"]

    if survives_partial and revoked_fully:
        verdict = "CORRECT: partial retraction preserves the surviving justification"
    elif not survives_partial:
        verdict = "OVER-REVOCATION: access lost while a valid justification remained"
    elif not revoked_fully:
        verdict = "OVER-PERMISSION: access survived with no justifying source"
    else:
        verdict = "UNDETERMINED"
    out["materializes_one_row_per_justification"] = distinct_rows
    out["verdict"] = verdict

    print(json.dumps(out, indent=2))
    return 0 if (survives_partial and revoked_fully) else 1


if __name__ == "__main__":
    sys.exit(main())
