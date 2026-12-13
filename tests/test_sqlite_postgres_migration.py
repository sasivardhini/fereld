"""Integration test for the offline migration. Requires an empty disposable PG database."""
import os
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from control_plane import config
from control_plane.database import Database, get_db, init_db
from control_plane.hosting import HostingPlatform
from control_plane.state import TaskRecord
from scripts.migrate_sqlite_to_postgres import migrate, TABLES, V2_SCHEMA_TABLES


class MigrationTests(unittest.TestCase):
    def test_offline_migration_retains_rows_and_refuses_overwrite(self):
        pg_mig_url = (os.environ.get("OPENMODAL_POSTGRES_MIGRATION_TEST_URL") or "").strip()
        if not pg_mig_url:
            if os.environ.get("OPENMODAL_REQUIRE_POSTGRES_MIGRATION") == "1":
                self.fail("OPENMODAL_POSTGRES_MIGRATION_TEST_URL missing while OPENMODAL_REQUIRE_POSTGRES_MIGRATION=1")
            self.skipTest("requires empty disposable PostgreSQL target")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.db"
            with patch.object(config, "DATABASE_URL", ""), patch.object(config, "DB_PATH", path):
                init_db()
                org = Database.create_organization("migration-test")["org_id"]
                key = Database.create_api_key("migration", org)
                Database.topup_wallet(org, 12.0)
                Database.deduct_wallet(org, 2.0, "job")
                Database.queue_put("queue", {"value": 42}, org)
                Database.kv_set("dictionary", "key", {"x": 1}, org)
                Database.save_secret("test-secret", {"TOKEN": "fixture-only"}, org)
                task = TaskRecord(task_id="migration-task", app_name="test", function_name="fn", image="python:3.10-slim", org_id=org, region="east", payload_b64="opaque", status="QUEUED")
                Database.save_task(task.model_dump())
                proj = HostingPlatform.create_project(org, "mig-proj")
                env = HostingPlatform.create_environment(org, proj["project_id"], "prod")
                app = HostingPlatform.create_app(org, proj["project_id"], env["env_id"], "mig-app")
                with closing(get_db()) as conn:
                    source_counts = {name: conn.execute(f"SELECT count(*) FROM {name}").fetchone()[0] for name in (*TABLES, *V2_SCHEMA_TABLES)}
            with patch.object(config, "DATABASE_URL", os.environ["OPENMODAL_POSTGRES_MIGRATION_TEST_URL"]):
                self.assertEqual(migrate(path), source_counts)
                with closing(get_db()) as conn:
                    self.assertEqual(conn.execute("SELECT name FROM hosted_apps WHERE app_id = ?", (app["app_id"],)).fetchone()["name"], "mig-app")
                self.assertEqual(Database.validate_token(key["token"])["org_id"], org)
                self.assertEqual(Database.get_wallet(org)["balance_usd"], 10.0)
                self.assertEqual(Database.get_secret("test-secret", org), {"TOKEN": "fixture-only"})
                self.assertEqual(Database.kv_get("dictionary", "key", org), {"x": 1})
                self.assertEqual(Database.get_active_tasks()[0]["region"], "east")
                Database.queue_put("queue", {"value": 43}, org)
                self.assertEqual(Database.queue_pop("queue", org), {"value": 42})
                self.assertEqual(Database.queue_pop("queue", org), {"value": 43})
                with self.assertRaisesRegex(ValueError, "not empty"):
                    migrate(path)
                self.assertEqual(Database.get_wallet(org)["balance_usd"], 10.0)
            with patch.object(config, "DATABASE_URL", ""), patch.object(config, "DB_PATH", path):
                self.assertEqual(Database.queue_size("queue", org), 1)
                self.assertEqual(Database.get_wallet(org)["balance_usd"], 10.0)


if __name__ == "__main__":
    unittest.main()
