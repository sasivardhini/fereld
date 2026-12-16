"""Regression tests for control-plane correctness fixes."""
import unittest

from tests._isolated_db import IsolatedDatabaseTestCase

from control_plane.durable_scheduler import _gpu_matches, _parse_gpu_requirement
from control_plane.gpu_manager import GPUInventoryManager


class GpuAnyMatchesEveryModelTests(IsolatedDatabaseTestCase):
    def test_any_parses_without_model_filter(self):
        for spec in ("any", "ANY", " Any ", "any:2", "2xany"):
            count, model = _parse_gpu_requirement(spec)
            self.assertIsNone(model, spec)
            self.assertGreaterEqual(count, 1, spec)
        self.assertEqual(_parse_gpu_requirement("any:2"), (2, None))
        self.assertEqual(_parse_gpu_requirement("A100"), (1, "a100"))

    def test_any_matches_worker_gpus_of_any_model(self):
        gpus = [{"name": "NVIDIA A100"}, {"name": "Tesla T4"}]
        self.assertTrue(_gpu_matches(gpus, "any"))
        self.assertTrue(_gpu_matches(gpus, "Any:2"))
        self.assertFalse(_gpu_matches(gpus, "any:3"))
        self.assertFalse(_gpu_matches([], "any"))

    def test_any_reserves_device_of_any_model(self):
        GPUInventoryManager.register_worker_gpus("w-any", [{"uuid": "GPU-1", "name": "NVIDIA L4", "vram_total_mb": 24000}])
        self.assertEqual(GPUInventoryManager.reserve_worker_gpus("w-any", "t-any", "any"), ["GPU-1"])


class AsgiSetupFailureSurfacesTests(unittest.TestCase):
    def _runner_namespace(self):
        from agent.worker import RUNNER_SCRIPT

        ns = {"__name__": "fereld_runner_under_test"}
        exec(compile(RUNNER_SCRIPT, "<runner>", "exec"), ns)
        return ns

    def test_failing_asgi_setup_raises_its_own_error(self):
        import asyncio

        ns = self._runner_namespace()

        def make_app():
            raise RuntimeError("model weights missing")

        with self.assertRaisesRegex(RuntimeError, "model weights missing"):
            ns["_resolve_asgi_app"](make_app)
        with self.assertRaisesRegex(RuntimeError, "model weights missing"):
            asyncio.run(ns["run_asgi_request"](make_app, {"method": "GET", "path": "/"}))

    def test_working_asgi_factory_still_resolves(self):
        import asyncio

        ns = self._runner_namespace()

        def make_app():
            async def app(scope, receive, send):
                await send({"type": "http.response.start", "status": 201, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})
            return app

        out = asyncio.run(ns["run_asgi_request"](make_app, {"method": "GET", "path": "/"}))
        self.assertEqual(out["status_code"], 201)
        self.assertEqual(out["body"], b"ok")


class MigrationRollbackOrderTests(IsolatedDatabaseTestCase):
    def test_only_newest_applied_migration_can_be_rolled_back(self):
        from control_plane.migrations import get_schema_status, rollback_migration, run_migrations

        latest = get_schema_status()["latest_version"]
        with self.assertRaisesRegex(ValueError, "newest"):
            rollback_migration(latest - 1)
        self.assertEqual(get_schema_status()["current_version"], latest)
        self.assertEqual(get_schema_status()["pending"], [])

        self.assertTrue(rollback_migration(latest))
        self.assertEqual(get_schema_status()["current_version"], latest - 1)
        self.assertTrue(rollback_migration(latest - 1))
        self.assertEqual(len(run_migrations()["applied"]), 2)
        self.assertEqual(get_schema_status()["current_version"], latest)

    def test_migration_17_adds_web_endpoint_columns_and_rolls_back(self):
        from control_plane.db_backend import get_db
        from control_plane.migrations import rollback_migration, run_migrations

        def cols():
            conn = get_db()
            try:
                return {r["name"] for r in conn.execute("PRAGMA table_info(web_endpoints)").fetchall()}
            finally:
                conn.close()

        self.assertTrue({"gpu_spec", "secrets_json"} <= cols())
        self.assertTrue(rollback_migration(17))
        self.assertFalse({"gpu_spec", "secrets_json"} & cols())
        self.assertEqual(run_migrations()["applied"], ["0017_web_endpoint_gpu_spec_and_secrets"])
        self.assertTrue({"gpu_spec", "secrets_json"} <= cols())


if __name__ == "__main__":
    unittest.main()
