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


if __name__ == "__main__":
    unittest.main()
