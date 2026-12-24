import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from control_plane import config
from control_plane.agent_platform import AgentPlatform, InferenceMeter
from control_plane.database import init_db
from control_plane.gpu_manager import GPUInventoryManager
from control_plane.observability import export_diagnostic_bundle, json_log_record, redact_secrets


class TestGpuInferenceObservability(unittest.TestCase):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_platform.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_gpu_uuid_allocation_and_vram_placement(self):
        GPUInventoryManager.register_worker_gpus(
            "w-gpu-1",
            [
                {"uuid": "GPU-1111", "name": "NVIDIA L40S", "vram_total_mb": 49152, "vram_free_mb": 49152},
                {"uuid": "GPU-2222", "name": "NVIDIA H100", "vram_total_mb": 81920, "vram_free_mb": 81920, "mig_profile": "1g.10gb"},
            ],
        )
        # Prefer H100 over L40S and require 60GB VRAM -> must select GPU-2222
        alloc = GPUInventoryManager.allocate_gpu("task-llm-1", required_vram_mb=60000, preferred_models=["H100", "L40S"])
        self.assertEqual(len(alloc), 1)
        self.assertEqual(alloc[0]["device_uuid"], "GPU-2222")

        # Cannot double-allocate GPU-2222 for another 60GB task
        alloc2 = GPUInventoryManager.allocate_gpu("task-llm-2", required_vram_mb=60000)
        self.assertEqual(alloc2, [])

        # Release frees GPU-2222
        self.assertEqual(GPUInventoryManager.release_gpu("task-llm-1"), 1)
        alloc3 = GPUInventoryManager.allocate_gpu("task-llm-2", required_vram_mb=60000)
        self.assertEqual(len(alloc3), 1)

    def test_inference_metering_integrity_and_approvals(self):
        InferenceMeter.record_token_usage("org-inf", "llama-3-70b", 120, 45, ttft_ms=32.5)
        summary = InferenceMeter.get_usage_summary("org-inf")
        self.assertEqual(summary["total_tokens"], 165)

        blob = b"model-weights-v1"
        digest = hashlib.sha256(blob).hexdigest()
        self.assertTrue(InferenceMeter.verify_artifact_sha256(blob, digest))
        self.assertFalse(InferenceMeter.verify_artifact_sha256(blob, "deadbeef"))

        gate = AgentPlatform.request_approval("org-inf", "deploy_prod", {"env": "prod"})
        self.assertEqual(gate["status"], "PENDING")
        resolved = AgentPlatform.resolve_approval(gate["gate_id"], "org-inf", approved=True, actor_id="admin-1")
        self.assertEqual(resolved["status"], "APPROVED")

    def test_observability_secret_redaction_and_diagnostic_bundle(self):
        payload = {"api_key": "om-secret-123", "nested": {"password": "pw", "safe": "ok"}}
        redacted = redact_secrets(payload)
        self.assertEqual(redacted["api_key"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["password"], "[REDACTED]")
        self.assertEqual(redacted["nested"]["safe"], "ok")

        log_line = json_log_record("info", "TASK_DONE", correlation_id="req-abc", token="secret-tok")
        parsed = json.loads(log_line)
        self.assertEqual(parsed["token"], "[REDACTED]")
        self.assertEqual(parsed["correlation_id"], "req-abc")

        bundle = export_diagnostic_bundle()
        self.assertIn("schema", bundle)
        self.assertIn("db_pool", bundle)
