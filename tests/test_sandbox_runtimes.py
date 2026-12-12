import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException
from agent.worker import OpenModalWorker
from control_plane.routes import sandboxes
from control_plane.state import WorkerInfo


class SandboxRuntimeTests(unittest.TestCase):
    def worker(self, runtimes):
        worker = object.__new__(OpenModalWorker)
        worker.active_sandboxes = {}
        worker.docker_client = MagicMock()
        worker.docker_client.info.return_value = {"Runtimes": runtimes}
        container = worker.docker_client.containers.run.return_value
        container.attrs = {"HostConfig": {"Runtime": "runsc"}}
        return worker

    def message(self, **kwargs):
        return dict({"request_id": "req", "sandbox_id": "sb-test", "runtime": "gvisor", "image": "python:3.10-slim", "cpu": 1, "memory": "512MiB", "timeout": 30}, **kwargs)

    def test_gvisor_never_falls_back_to_default_runtime(self):
        w = self.worker({"runc": {}})
        ws = AsyncMock()
        asyncio.run(w._create_sandbox(ws, self.message()))
        w.docker_client.containers.run.assert_not_called()
        self.assertEqual(json.loads(ws.send.call_args.args[0])["status"], "ERROR")

    def test_gvisor_runtime_verified_and_network_disabled(self):
        w = self.worker({"runsc": {}})
        ws = AsyncMock()
        asyncio.run(w._create_sandbox(ws, self.message()))
        args = w.docker_client.containers.run.call_args.kwargs
        self.assertEqual(args["runtime"], "runsc")
        self.assertEqual(args["network_mode"], "none")
        self.assertEqual(args["cap_drop"], ["ALL"])
        self.assertEqual(args["user"], "65534:65534")
        self.assertEqual(json.loads(ws.send.call_args.args[0])["runtime"], "gvisor")

    def test_runtime_mismatch_destroys_container(self):
        w = self.worker({"runsc": {}})
        container = w.docker_client.containers.run.return_value
        container.attrs = {"HostConfig": {"Runtime": "runc"}}
        ws = AsyncMock()
        asyncio.run(w._create_sandbox(ws, self.message()))
        container.remove.assert_called_once_with(force=True)
        self.assertEqual(json.loads(ws.send.call_args.args[0])["status"], "ERROR")
        self.assertEqual(w.active_sandboxes, {})

    def test_gvisor_requires_network_isolation(self):
        w = self.worker({"runsc": {}})
        ws = AsyncMock()
        asyncio.run(w._create_sandbox(ws, self.message(allow_network=True)))
        w.docker_client.containers.run.assert_not_called()
        self.assertEqual(json.loads(ws.send.call_args.args[0])["status"], "ERROR")

    def test_api_never_routes_gvisor_to_docker_only_worker(self):
        worker = WorkerInfo(worker_id="docker", hostname="docker")
        with patch.object(sandboxes.state, "workers", {"docker": worker}), patch.object(sandboxes.state, "worker_sockets", {"docker": AsyncMock()}):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(sandboxes.create_sandbox(sandboxes.SandboxCreateRequest(runtime="gvisor"), {"org_id": "test"}))
            self.assertEqual(ctx.exception.status_code, 503)

    def test_api_routes_to_matching_worker_and_records_runtime(self):
        normal = WorkerInfo(worker_id="normal", hostname="normal")
        isolated = WorkerInfo(worker_id="isolated", hostname="isolated", sandbox_runtimes=["docker", "gvisor"])
        socket = AsyncMock()
        other = AsyncMock()
        with patch.object(sandboxes.state, "workers", {"normal": normal, "isolated": isolated}), patch.object(sandboxes.state, "worker_sockets", {"normal": other, "isolated": socket}), patch.object(sandboxes.state, "await_sandbox_response", AsyncMock(return_value={"status": "CREATED", "runtime": "gvisor"})), patch.object(sandboxes.Database, "save_sandbox", return_value={"runtime": "gvisor"}) as save:
            result = asyncio.run(sandboxes.create_sandbox(sandboxes.SandboxCreateRequest(runtime="gvisor"), {"org_id": "test"}))
        self.assertEqual(result["sandbox"]["runtime"], "gvisor")
        other.send_json.assert_not_called()
        self.assertFalse(socket.send_json.call_args.args[0]["allow_network"])
        self.assertEqual(save.call_args.kwargs["runtime"], "gvisor")


if __name__ == "__main__":
    unittest.main()
