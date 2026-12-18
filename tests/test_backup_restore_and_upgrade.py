"""Verification tests for SQLite backup/restore and schema upgrade/downgrade paths."""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database
from control_plane.db_backend import db_transaction, get_db
from control_plane.migrations import get_schema_status, rollback_migration, run_migrations
from scripts.backup_sqlite import backup_database
from tests._isolated_db import IsolatedDatabaseTestCase


class BackupRestoreAndUpgradeTests(IsolatedDatabaseTestCase):
    def test_sqlite_backup_and_restore_preserves_all_state(self):
        org = Database.create_organization("backup-restore-org")["org_id"]
        Database.save_task({
            "task_id": "task-backup-1",
            "org_id": org,
            "app_name": "backup-app",
            "function_name": "fn",
            "image": "python:3.10-slim",
            "payload_b64": "ZHVtbXk=",
            "status": "COMPLETED",
            "created_at": time.time(),
        })
        with db_transaction(immediate=True) as (_conn, cur):
            cur.execute(
                """
                INSERT INTO manifest_deployments
                    (org_id, name, project_id, env_id, spec_hash, policies_json, services_json, order_json, status, fencing_token, updated_at)
                VALUES (?, ?, ?, ?, ?, '{}', '{}', '[]', 'ACTIVE', 7, ?)
                """,
                (org, "stack-1", "proj-1", "env-1", "hash-1", time.time()),
            )

        import control_plane.config as cp_config
        db_path = Path(cp_config.DB_PATH)
        with tempfile.TemporaryDirectory() as bdir:
            backup_path = Path(bdir) / "fereld-backup.db"
            backup_database(db_path, backup_path)
            self.assertTrue(backup_path.is_file())
            with self.assertRaises(FileExistsError):
                backup_database(db_path, backup_path)

            # Simulate accidental data loss on primary DB
            with db_transaction(immediate=True) as (_conn, cur):
                cur.execute("DELETE FROM tasks WHERE task_id = ?", ("task-backup-1",))
                cur.execute("DELETE FROM manifest_deployments WHERE org_id = ?", (org,))

            # Restore from verified backup
            shutil.copy2(backup_path, db_path)

            with sqlite3.connect(str(db_path)) as check_conn:
                self.assertEqual(check_conn.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                task_row = check_conn.execute("SELECT status FROM tasks WHERE task_id = ?", ("task-backup-1",)).fetchone()
                man_row = check_conn.execute(
                    "SELECT status, fencing_token FROM manifest_deployments WHERE org_id = ? AND name = ?",
                    (org, "stack-1"),
                ).fetchone()
                self.assertEqual(task_row, ("COMPLETED",))
                self.assertEqual(man_row, ("ACTIVE", 7))

    def test_schema_upgrade_downgrade_preserves_manifest_data(self):
        status = get_schema_status()
        self.assertEqual(status["current_version"], status["latest_version"])

        org = Database.create_organization("upgrade-org")["org_id"]
        with db_transaction(immediate=True) as (_conn, cur):
            cur.execute(
                """
                INSERT INTO manifest_deployments
                    (org_id, name, project_id, env_id, spec_hash, policies_json, services_json, order_json, status, fencing_token, updated_at)
                VALUES (?, ?, ?, ?, ?, '{}', '{}', '[]', 'ACTIVE', 3, ?)
                """,
                (org, "upgrade-stack", "proj-u", "env-u", "hash-u", time.time()),
            )

        self.assertTrue(rollback_migration(18))
        self.assertTrue(rollback_migration(17))
        self.assertTrue(rollback_migration(16))
        self.assertEqual(get_schema_status()["current_version"], 15)

        run_migrations()
        self.assertEqual(get_schema_status()["current_version"], status["latest_version"])

        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT status FROM manifest_deployments WHERE org_id = ? AND name = ?",
                (org, "upgrade-stack"),
            )
            row = cur.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "ACTIVE")
        finally:
            cur.close()
            conn.close()

    def test_ai_model_endpoint_recovery_verification(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from sdk.fereld.recovery import verify_model_endpoint

        class _OllamaMock(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/tags":
                    body = json.dumps({"models": [{"name": "qwen2.5:0.5b"}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _OllamaMock)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            ok = verify_model_endpoint(url, expected_model="qwen2.5:0.5b")
            self.assertTrue(ok["ok"])
            self.assertIn("qwen2.5:0.5b", ok["models"])
            with self.assertRaisesRegex(RuntimeError, "missing-model"):
                verify_model_endpoint(url, expected_model="missing-model")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
