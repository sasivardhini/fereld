"""Test transactional wallet behavior and production operations contracts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from pydantic import ValidationError

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.routes import autoscaler, billing, health, rbac
from scripts.backup_sqlite import backup_database


class AtomicWalletTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.db"
        self.addCleanup(patch.stopall)
        patch.object(config, "DB_PATH", self.db).start()
        init_db()

    def test_concurrent_debits_cannot_overspend(self):
        Database.topup_wallet("tenant", 10.0)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: Database.deduct_wallet("tenant", 2.0, f"job-{i}"), range(16)))
        self.assertEqual(sum(results), 5)
        self.assertEqual(Database.get_wallet("tenant")["balance_usd"], 0)
        self.assertEqual(len(Database.list_transactions("tenant")), 6)

    def test_concurrent_task_replays_are_charged_once(self):
        Database.topup_wallet("tenant", 10.0)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: Database.deduct_wallet("tenant", 2.0, "same-task"), range(12)))
        self.assertTrue(all(results))
        self.assertEqual(Database.get_wallet("tenant")["balance_usd"], 8)
        self.assertEqual(len(Database.list_transactions("tenant")), 2)
        with self.assertRaises(ValueError):
            Database.deduct_wallet("tenant", 3.0, "same-task")

    def test_chargeback_ledger_matches_clamped_balance(self):
        # Regression: a chargeback larger than the balance clamped the wallet at zero but recorded
        # the full amount, so the balance no longer equalled the sum of the ledger.
        Database.topup_wallet("tenant", 1.00)
        Database.reconcile_refund_or_chargeback("tenant", 0.70, kind="CHARGEBACK", idempotency_key="cb-1")
        wallet = Database.reconcile_refund_or_chargeback("tenant", 0.70, kind="CHARGEBACK", idempotency_key="cb-2")
        self.assertEqual(wallet["balance_cents"], 0)
        txs = Database.list_transactions("tenant")
        debited = sum(t["amount_cents"] for t in txs if t["type"] == "CHARGEBACK")
        credited = sum(t["amount_cents"] for t in txs if t["type"] == "TOPUP")
        self.assertEqual(credited - debited, wallet["balance_cents"])
        self.assertEqual(sorted(t["amount_cents"] for t in txs if t["type"] == "CHARGEBACK"), [30, 70])

    def test_new_tenant_has_no_unearned_credit(self):
        self.assertFalse(Database.deduct_wallet("new-tenant", 1.0, "job"))
        self.assertEqual(Database.get_wallet("new-tenant")["balance_usd"], 0)

    def test_nonfinite_and_nonpositive_amounts_rejected(self):
        for amount in (0, -1, float("nan"), float("inf")):
            with self.subTest(amount=amount):
                with self.assertRaises(ValueError):
                    Database.topup_wallet("tenant", amount)
                with self.assertRaises(ValueError):
                    Database.deduct_wallet("tenant", amount)

    def test_readiness_checks_schema(self):
        self.assertEqual(health.ready(), {"status": "ready"})
        with patch.object(config, "DB_PATH", Path(self.tmp.name) / "empty.db"):
            self.assertEqual(health.ready().status_code, 503)

    def test_backup_includes_committed_wal_data_and_refuses_overwrite(self):
        target = Path(self.tmp.name) / "backup.db"
        with closing(sqlite3.connect(str(self.db))) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE backup_probe (value TEXT)")
            conn.execute("INSERT INTO backup_probe VALUES ('committed')")
            conn.commit()
            backup_database(self.db, target)
            with closing(sqlite3.connect(str(target))) as restored:
                self.assertEqual(restored.execute("SELECT value FROM backup_probe").fetchone()[0], "committed")
            with self.assertRaises(FileExistsError):
                backup_database(self.db, target)


class OperationsBoundaryTests(unittest.TestCase):
    def test_org_creation_requires_root(self):
        with patch.object(rbac.Database, "create_organization") as create:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(rbac.create_org(rbac.OrgCreateRequest(name="new"), {"role": "admin"}))
            self.assertEqual(ctx.exception.status_code, 403)
            create.assert_not_called()

    def test_autoscaler_cannot_be_enabled_by_config_only(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(autoscaler.configure_autoscaler(autoscaler.AutoscalerConfigRequest(enabled=True), {"is_root_admin": True}))
        self.assertEqual(ctx.exception.status_code, 501)

    def test_autoscaler_requires_root_and_positive_limits(self):
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(autoscaler.configure_autoscaler(autoscaler.AutoscalerConfigRequest(enabled=False), {"role": "admin"}))
        self.assertEqual(ctx.exception.status_code, 403)
        with self.assertRaises(ValidationError):
            autoscaler.AutoscalerConfigRequest(max_cloud_workers=-1)

    def test_unsupported_database_url_fails_closed(self):
        with patch.object(config, "DATABASE_URL", "mysql://localhost/fereld"):
            with self.assertRaisesRegex(RuntimeError, "Unsupported FERELD_DATABASE_URL"):
                config.validate_startup_credentials("127.0.0.1")

    def test_invalid_topup_rejected_at_api_boundary(self):
        for value in (float("inf"), float("nan"), 0, 1000001):
            with self.assertRaises(ValidationError):
                billing.TopupRequest(amount_usd=value)


if __name__ == "__main__":
    unittest.main()
