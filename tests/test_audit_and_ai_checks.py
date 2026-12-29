"""Audit log tampering, who can read secrets, and stored AI check results."""
import asyncio
import json
import unittest

from control_plane.database import Database
from control_plane.db_backend import db_transaction
from control_plane.main import app
from control_plane.security import AuditLog
from tests._isolated_db import IsolatedDatabaseTestCase
from tests.test_security_and_worker import _asgi_request


def sql(statement, *args):
    with db_transaction(immediate=True) as (_, cur):
        cur.execute(statement, args)


class AuditLogTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        for name in ("a", "b", "c"):
            AuditLog.record(actor_id=name, actor_role="admin", action="X", resource_type="secret",
                            ip_address="10.0.0.1", details={"name": name})
        self.assertEqual(AuditLog.verify_chain()["head"]["entries"], 3)

    def reason(self):
        return AuditLog.verify_chain().get("reason")

    def test_every_field_is_covered(self):
        for column in ("org_id", "actor_id", "actor_role", "action", "resource_type", "resource_id", "status", "ip_address", "details_json"):
            with self.subTest(column=column), db_transaction() as (_, cur):
                cur.execute(f"SELECT {column} AS v FROM audit_logs WHERE id = 2")
                before = cur.fetchone()["v"]
            sql(f"UPDATE audit_logs SET {column} = 'changed' WHERE id = 2")
            self.assertEqual(self.reason(), "entry_hash_mismatch")
            sql(f"UPDATE audit_logs SET {column} = ? WHERE id = 2", before)
            self.assertIsNone(self.reason())

    def test_deleting_the_newest_entry_stays_visible(self):
        sql("DELETE FROM audit_logs WHERE id = 3")
        self.assertEqual(self.reason(), "entries_missing")
        AuditLog.record(actor_id="d", actor_role="admin", action="X", resource_type="secret")
        self.assertFalse(AuditLog.verify_chain()["valid"])

    def test_removed_or_edited_head_stays_visible(self):
        sql("UPDATE audit_head SET entries = 2")
        self.assertEqual(self.reason(), "head_mac_mismatch")
        AuditLog.record(actor_id="d", actor_role="admin", action="X", resource_type="secret")
        self.assertEqual(self.reason(), "head_mac_mismatch")
        sql("DELETE FROM audit_head")
        self.assertEqual(self.reason(), "head_missing")
        AuditLog.record(actor_id="e", actor_role="admin", action="X", resource_type="secret")
        self.assertEqual(self.reason(), "head_missing")


class UpgradedAuditLogTests(IsolatedDatabaseTestCase):
    def test_entries_from_before_the_upgrade_are_sealed(self):
        prev = "0" * 64
        for actor in ("old-1", "old-2"):
            row = {"org_id": "o", "actor_id": actor, "actor_role": "admin", "action": "X", "resource_type": "t",
                   "resource_id": "", "status": "ALLOWED", "created_at": 1000.5}
            entry = AuditLog._legacy_entry_hash(row, prev)
            sql("INSERT INTO audit_logs (org_id, actor_id, actor_role, action, resource_type, resource_id, status, details_json, "
                "created_at, prev_hash, entry_hash) VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?)", *row.values(), prev, entry)
            prev = entry
        self.assertEqual(AuditLog.verify_chain(), {"valid": True, "checked": 2, "sealed": False})
        AuditLog.record(actor_id="new", actor_role="admin", action="X", resource_type="t")
        self.assertTrue(AuditLog.verify_chain()["sealed"])
        sql("UPDATE audit_logs SET details_json = 'edited' WHERE id = 1")
        self.assertEqual(AuditLog.verify_chain()["reason"], "legacy_entries_changed")


class ApiTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.orgs = [Database.create_organization(n)["org_id"] for n in ("one", "two")]

    def call(self, method, path, role=None, org=0, body=None):
        headers = {"Content-Type": "application/json"}
        if role:
            headers["Authorization"] = "Bearer " + Database.create_api_key(role, self.orgs[org], role=role)["token"]
        raw = json.dumps(body).encode() if body is not None else b""
        status, answer = asyncio.run(_asgi_request(app, method, path, headers=headers, body=raw))
        return status, json.loads(answer)

    def test_only_admins_read_secret_values(self):
        self.assertEqual(self.call("POST", "/v1/secrets", "member", body={"name": "s", "env_vars": {"K": "v"}})[0], 200)
        self.assertEqual(self.call("GET", "/v1/secrets/s", "admin")[1]["env_vars"], {"K": "v"})
        for role in ("member", "read_only"):
            self.assertEqual(self.call("GET", "/v1/secrets/s", role)[0], 403)
        self.assertEqual(self.call("GET", "/v1/secrets", "member")[1]["secrets"][0]["keys"], ["K"])

    def test_ai_checks_are_kept_per_organization(self):
        report = {"suite": "shop", "passed": False, "total": 1, "passed_count": 0, "answer": "private text", "cases": [
            {"id": "r", "name": "Refund", "passed": False, "body": "private text",
             "diagnosis": {"stage": "s", "reason": "r"}}]}
        url = "/v1/ai-checks"
        self.assertEqual(self.call("POST", url, body=report)[0], 401)
        self.assertEqual(self.call("POST", url, "read_only", body=report)[0], 403)
        self.assertEqual(self.call("POST", url, "member", body=report)[0], 200)
        runs = self.call("GET", url, "read_only")[1]["runs"]
        self.assertEqual([r["suite"] for r in runs], ["shop"])
        self.assertNotIn("private", json.dumps(runs))
        self.assertEqual(self.call("GET", url, "admin", org=1)[1], {"runs": []})
        self.assertEqual(self.call("POST", url, "member", body={**report, "suite": "x" * 201})[0], 422)


if __name__ == "__main__":
    unittest.main()
