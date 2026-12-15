import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database


from tests._isolated_db import IsolatedDatabaseTestCase


class GpuAndInferenceTests(IsolatedDatabaseTestCase):
    def test_gpu_zero_free_vram_is_not_treated_as_full_free(self):
        from control_plane.gpu_manager import GPUInventoryManager

        GPUInventoryManager.register_worker_gpus(
            "w-gpu-zero",
            [{"uuid": "GPU-ZERO-FREE", "name": "NVIDIA A100", "vram_total_mb": 81920, "vram_free_mb": 0}],
        )
        # Must NOT allocate a 0-free-VRAM GPU when 1024 MB is required
        self.assertEqual(GPUInventoryManager.allocate_gpu("t-need-vram", required_vram_mb=1024), [])

    def test_inference_children_require_valid_configuration_and_persistence(self):
        import socket
        from control_plane.agent_platform import InferenceEngineAdapter

        def start(engine="llama_cpp", **kwargs):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            return InferenceEngineAdapter.start_local_server(engine, port=port, log_dir=self._tmp.name, **kwargs)

        with patch("shutil.which", return_value=None):
            for engine in ("ollama", "llama_cpp"):
                with self.subTest(engine=engine), self.assertRaisesRegex(RuntimeError, "binary not found"):
                    start(engine)
        with self.assertRaises(ValueError):
            InferenceEngineAdapter.start_local_server("ollama", port=0)
        with self.assertRaises(ValueError):
            start("unknown")
        with patch("shutil.which", return_value="/operator/bin/llama-server"):
            with self.assertRaisesRegex(ValueError, "model_path"):
                start()
            proc = MagicMock(pid=123)
            proc.poll.return_value = None
            with (
                patch("subprocess.Popen", return_value=proc) as launch,
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
            ):
                with patch.object(Database, "save_provider_resource", side_effect=RuntimeError("database unavailable")):
                    with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                        start(model_path="/models/test.gguf")
                proc.terminate.assert_called_once()
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
                record = start(model_path="/models/test.gguf")
                self.assertIn("/models/test.gguf", launch.call_args.args[0])
                proc.poll.return_value = 0
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
                ended = Database.get_provider_resource("inference", record["process_id"], "default-org")
                self.assertEqual(ended["status"], "STOPPED")

    def test_skypilot_and_local_inference_lifecycle(self):
        import subprocess
        from unittest.mock import MagicMock
        from control_plane.agent_platform import InferenceEngineAdapter
        from control_plane.gpu_manager import (
            get_skypilot_cluster_status,
            launch_skypilot_cluster,
            terminate_skypilot_cluster,
        )

        # 1. SkyPilot fails closed without FERELD_ALLOW_CLOUD_PROVISION=1
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FERELD_ALLOW_CLOUD_PROVISION", None)
            with self.assertRaises(PermissionError):
                launch_skypilot_cluster(provider="aws", gpu_type="A100")

        # 2. Authorized mocked SkyPilot launch/status/terminate + tenant isolation
        with patch.dict(os.environ, {"FERELD_ALLOW_CLOUD_PROVISION": "1"}), patch(
            "shutil.which", return_value="/usr/local/bin/sky"
        ), patch("subprocess.run", return_value=subprocess.CompletedProcess(["sky"], 0, stdout="UP", stderr="")):
            launched = launch_skypilot_cluster(org_id="org-sky-a", provider="aws", gpu_type="L4")
            self.assertEqual(launched["status"], "LAUNCHED")
            with self.assertRaises(PermissionError):
                get_skypilot_cluster_status(launched["cluster_name"], org_id="org-sky-b")
            with self.assertRaises(PermissionError):
                terminate_skypilot_cluster(launched["cluster_name"], org_id="org-sky-b")
            st = get_skypilot_cluster_status(launched["cluster_name"], org_id="org-sky-a")
            self.assertEqual(st["raw_status"], "UP")
            term = terminate_skypilot_cluster(launched["cluster_name"], org_id="org-sky-a")
            self.assertEqual(term["status"], "TERMINATED")
            Database.save_provider_resource("skypilot", "c1", "default-org", {"status": "LAUNCHED"})
            Database.kv_set("skypilot_clusters", "tenant-dict", {"status": "LAUNCHED"}, "default-org")
            with self.assertRaises(PermissionError):
                get_skypilot_cluster_status("tenant-dict")

        # 3. Local inference server start / health / stop lifecycle
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _HealthyServer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _HealthyServer)
        hp = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.assertTrue(InferenceEngineAdapter.check_server_health(f"http://127.0.0.1:{hp}"))
            self.assertFalse(InferenceEngineAdapter.check_server_health("http://127.0.0.1:9", timeout=0.2))

            with patch("shutil.which", return_value="/operator/bin/ollama"), patch("subprocess.Popen") as launch:
                with self.assertRaisesRegex(RuntimeError, "unavailable"):
                    InferenceEngineAdapter.start_local_server("ollama", port=hp, log_dir=self._tmp.name)
                launch.assert_not_called()

            import socket
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            fake_proc = MagicMock(pid=os.getpid())
            fake_proc.poll.return_value = None
            with (
                patch("shutil.which", return_value="/operator/bin/ollama"),
                patch("subprocess.Popen", return_value=fake_proc) as launch,
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
            ):
                started = InferenceEngineAdapter.start_local_server("ollama", port=port, log_dir=self._tmp.name)
                self.assertEqual(launch.call_args.kwargs["env"]["OLLAMA_HOST"], f"127.0.0.1:{port}")
                self.assertEqual(InferenceEngineAdapter.resolve_endpoint("ollama"), f"http://127.0.0.1:{port}/v1")
                with self.assertRaisesRegex(RuntimeError, "already"):
                    InferenceEngineAdapter.start_local_server("ollama", port=port, log_dir=self._tmp.name)
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [started])
                self.assertTrue(InferenceEngineAdapter.stop_local_server(started["process_id"]))
                fake_proc.terminate.assert_called_once()
                record = Database.get_provider_resource("inference", started["process_id"], "default-org")
                self.assertEqual(record["status"], "STOPPED")

            # Recycled/unrelated OS PID must NOT be signaled
            Database.kv_set("inference_servers", "ollama:11888", {"process_id": "ollama:11888", "pid": 12345, "engine": "ollama", "endpoint": "http://127.0.0.1:11888/v1", "status": "RUNNING"}, "default-org")
            self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(1, "ollama"))
            with patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 1, stdout="", stderr="")):
                self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(12345, "ollama"))
            with patch("subprocess.run", side_effect=OSError("ps missing")):
                self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(12345, "ollama"))
            with patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 0, stdout="/usr/bin/python3 unrelated.py\n", stderr="")), patch("os.kill") as m_kill:
                self.assertFalse(InferenceEngineAdapter.stop_local_server("ollama:11888"))
                m_kill.assert_not_called()
            Database.kv_set("inference_servers", "ollama:11889", {"process_id": "ollama:11889", "pid": 12346, "engine": "ollama", "endpoint": "http://127.0.0.1:11889/v1", "status": "RUNNING"}, "default-org")
            with patch.object(InferenceEngineAdapter, "_is_expected_inference_pid", return_value=False):
                InferenceEngineAdapter.recover_local_servers()
                self.assertEqual(Database.kv_get("inference_servers", "ollama:11889", "default-org")["status"], "STOPPED")

            stalled_proc = MagicMock()
            stalled_proc.poll.return_value = None
            stalled_proc.wait.side_effect = [subprocess.TimeoutExpired("llama-server", 5), 0]
            with (
                patch("shutil.which", return_value="/operator/bin/llama-server"),
                patch("subprocess.Popen", return_value=stalled_proc),
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=False),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed readiness"):
                    InferenceEngineAdapter.start_local_server(
                        "llama_cpp", model_path="/tmp/m.gguf", port=port, ready_timeout=0.1, log_dir=self._tmp.name,
                    )
                stalled_proc.terminate.assert_called_once()
                stalled_proc.kill.assert_called_once()

            Database.kv_set("inference_servers", "tenant-dict", {"pid": os.getpid(), "status": "RUNNING"}, "default-org")
            self.assertFalse(InferenceEngineAdapter.stop_local_server("tenant-dict"))
            self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertFalse(InferenceEngineAdapter.stop_local_server("nonexistent"))

        # 4. SkyPilot provider-backed spend cap & failure paths
        with self.assertRaisesRegex(ValueError, "Spend cap exceeded"):
            launch_skypilot_cluster(provider="aws", gpu_type="H100", max_hourly_usd=1.0, estimated_hourly_usd=0.01)

        with patch.dict(os.environ, {"FERELD_ALLOW_CLOUD_PROVISION": "1"}), patch(
            "shutil.which", return_value="/usr/local/bin/sky"
        ), patch("subprocess.run", return_value=subprocess.CompletedProcess(["sky"], 1, stdout="", stderr="boom")):
            with self.assertRaises(RuntimeError):
                launch_skypilot_cluster(provider="aws", gpu_type="L4")
            with self.assertRaises(RuntimeError):
                get_skypilot_cluster_status("c1")
            with self.assertRaises(RuntimeError):
                terminate_skypilot_cluster("c1")


if __name__ == "__main__":
    unittest.main()
