import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.agent_platform import BrowserSandboxRunner, TemporalWorkflowAdapter


from tests._isolated_db import IsolatedDatabaseTestCase


class BrowserSandboxTests(IsolatedDatabaseTestCase):
    def test_temporal_adapter_and_browser_sandbox_ssrf_guards(self):
        tcfg = TemporalWorkflowAdapter.build_worker_config(task_queue="agent-q")
        self.assertEqual(tcfg["task_queue"], "agent-q")
        self.assertEqual(tcfg["backend"], "temporal")
        with self.assertRaises(ValueError):
            TemporalWorkflowAdapter.build_worker_config(task_queue="  ")

        # SSRF and insecure runtime rejections
        for bad_url in ("http://localhost:8000", "http://127.0.0.1/admin", "http://169.254.169.254/latest", "ftp://example.com"):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.create_session_spec("org-b", "ws-1", bad_url)
        with self.assertRaises(ValueError):
            BrowserSandboxRunner.create_session_spec("org-b", "ws-1", "https://example.com", runtime="docker")

        spec = BrowserSandboxRunner.create_session_spec("org-b", "ws-1", "https://example.com/docs", runtime="gvisor")
        self.assertTrue(spec["headless"])
        self.assertEqual(spec["network_egress"], "controlled-https-only")

    def test_browser_sandbox_enforces_dns_redirect_and_isolated_runtime(self):
        import json
        import socket
        import subprocess

        # 1. DNS resolution returning private/metadata IP must be blocked
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.validate_target_url("https://rebind.example/meta", strict_dns=True)

        # 2. Must fail closed when requested gVisor/Kata runtime is unavailable on host
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            with patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(["docker", "info"], 0, stdout='{"runc":{}}', stderr=""),
            ):
                with self.assertRaises(RuntimeError):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor")
                with self.assertRaises(RuntimeError):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="kata")

        # 3. Verify execution runs strictly in isolated container with hardened flags (not in control plane)
        captured_cmds = []

        def _fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            if cmd[1:3] == ["info", "--format"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"runc":{},"runsc":{"path":"/usr/bin/runsc"}}', stderr="")
            if cmd[1:3] == ["network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"http_status": 200, "title": "Example", "content_excerpt": "Isolated OK"}) + "\n",
                stderr="",
            )

        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]), patch(
            "shutil.which", return_value="/usr/bin/docker"
        ), patch("subprocess.run", side_effect=_fake_run):
            # Must fail closed by default when no --internal egress network + proxy is configured
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("FERELD_BROWSER_EGRESS_NETWORK", None)
                os.environ.pop("FERELD_BROWSER_EGRESS_PROXY", None)
                os.environ.pop("FERELD_ALLOW_UNFILTERED_SANDBOX_EGRESS", None)
                with self.assertRaisesRegex(RuntimeError, "genuine network-level egress policy required"):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor")
            # With --internal network + filtering proxy configured, passes --network=<egress_net> + proxy env
            with patch.dict(
                os.environ,
                {
                    "FERELD_BROWSER_EGRESS_NETWORK": "fereld-egress",
                    "FERELD_BROWSER_EGRESS_PROXY": "http://10.89.0.2:3128",
                },
            ):
                res = BrowserSandboxRunner.execute_session(
                    "org-b",
                    "ws-1",
                    "https://example.com",
                    runtime="gvisor",
                    selector="body",
                    allowed_domains=["example.com"],
                )
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["isolated_runtime"], "runsc")
        self.assertEqual(res["title"], "Example")
        run_cmd = captured_cmds[-1]
        self.assertIn("--runtime=runsc", run_cmd)
        self.assertIn("--cap-drop=ALL", run_cmd)
        self.assertIn("--security-opt=no-new-privileges:true", run_cmd)
        self.assertIn("--read-only", run_cmd)
        self.assertIn("--user=65534:65534", run_cmd)
        self.assertIn("--network=fereld-egress", run_cmd)
        self.assertIn("HTTP_PROXY=http://10.89.0.2:3128", run_cmd)

        # 3b. Verify network_mode='none' passes --network=none
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]), patch(
            "shutil.which", return_value="/usr/bin/docker"
        ), patch("subprocess.run", side_effect=_fake_run):
            captured_cmds.clear()
            BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor", network_mode="none")
            self.assertIn("--network=none", captured_cmds[-1])

        # 4. Verify generated sandbox script enforces redirect & egress domain restrictions
        script = BrowserSandboxRunner._build_sandbox_browser_script("https://example.com", "body", 5000, ["example.com"])
        self.assertIn("max_redirects=0", script)
        self.assertIn("Blocked by egress allowlist", script)
        self.assertIn("Blocked non-public DNS IP", script)

    def test_browser_runtime_resolver_edge_cases(self):
        import socket
        import subprocess

        with patch("shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="err")
        ):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout="not-json", stderr="")
        ):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"kata-runtime":{}}', stderr="")
        ):
            self.assertEqual(BrowserSandboxRunner._resolve_isolated_docker_runtime("kata"), "kata-runtime")
            # Requesting firecracker MUST NOT fall back to kata-runtime
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("firecracker")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"firecracker":{}}', stderr="")
        ):
            self.assertEqual(BrowserSandboxRunner._resolve_isolated_docker_runtime("firecracker"), "firecracker")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"runc":{}}', stderr="")
        ):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("docker")
        with patch("socket.getaddrinfo", side_effect=socket.gaierror("offline")):
            self.assertEqual(BrowserSandboxRunner.validate_target_url("https://example.com", strict_dns=False), "https://example.com")
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.validate_target_url("https://example.com", strict_dns=True)


if __name__ == "__main__":
    unittest.main()
