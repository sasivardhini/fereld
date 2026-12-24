"""Runs tasks and sandboxes through the worker against a real Docker daemon, without a control plane."""

import asyncio
import base64
import json
import os
import sys
import time
import unittest

import cloudpickle
import docker

from agent.worker import FereldWorker

IMAGE = f"python:{sys.version_info.major}.{sys.version_info.minor}-slim"


def _add(a, b):
    print("adding")
    return a + b


def _count():
    yield from range(3)


def _divide():
    numerator = 41
    return numerator / 0


def _sleep():
    import time as clock
    clock.sleep(60)


class RecordingSocket:
    def __init__(self):
        self.messages = []

    async def send(self, raw):
        self.messages.append(json.loads(raw))

    def of(self, kind):
        return [m for m in self.messages if m["type"] == kind]


class LiveWorkerTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        required = os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1"
        try:
            client = docker.from_env()
            client.images.get(IMAGE)
        except Exception as exc:
            if required:
                raise AssertionError(f"Docker with {IMAGE} is required: {exc}") from exc
            raise unittest.SkipTest(f"needs Docker with {IMAGE}")
        # User functions are defined in this module, which the container cannot import.
        cloudpickle.register_pickle_by_value(sys.modules[__name__])
        cls.addClassCleanup(cloudpickle.unregister_pickle_by_value, sys.modules[__name__])

    def setUp(self):
        self.worker = FereldWorker("http://127.0.0.1:9", "test-token", worker_id=f"live-test-{os.getpid()}")
        self.socket = RecordingSocket()
        self.addCleanup(self._remove_leftovers)

    def _containers(self):
        label = f"fereld.worker_instance={self.worker.instance_id}"
        return self.worker.docker_client.containers.list(all=True, filters={"label": label})

    def _remove_leftovers(self):
        for container in self._containers():
            container.remove(force=True)

    async def run_task(self, func, *args, task_id="live-task", **fields):
        payload = cloudpickle.dumps({"func": func, "args": args, "kwargs": {}})
        task = {
            "task_id": task_id, "org_id": "default-org", "app_name": "live", "function_name": func.__name__,
            "image": IMAGE, "payload_b64": base64.b64encode(payload).decode(), "timeout": 30, **fields,
        }
        await self.worker._execute_task(self.socket, task)

    def result(self):
        [done] = self.socket.of("TASK_COMPLETE")
        return cloudpickle.loads(base64.b64decode(done["result_b64"]))

    async def test_result_and_logs_come_back_and_nothing_is_left_running(self):
        await self.run_task(_add, 2, 3)
        self.assertEqual(self.result(), 5)
        self.assertIn("adding", "".join(m["data"] for m in self.socket.of("LOG")))
        self.assertEqual(self._containers(), [])

    async def test_generator_items_are_streamed(self):
        await self.run_task(_count)
        self.assertEqual(len(self.socket.of("YIELD")), 3)

    async def test_exception_reports_the_failing_frame(self):
        await self.run_task(_divide)
        [failed] = self.socket.of("TASK_FAILED")
        self.assertIn("ZeroDivisionError", failed["error"])
        self.assertEqual(failed["debug_context"]["frames"][-1]["locals"]["numerator"], "41")
        self.assertEqual(self._containers(), [])

    async def test_unusable_memory_limit_fails_the_task_before_a_container_starts(self):
        await self.run_task(_add, 1, 1, memory="lots")
        [failed] = self.socket.of("TASK_FAILED")
        self.assertIn("Invalid memory limit", failed["error"])
        self.assertEqual(self._containers(), [])

    async def test_timeout_stops_the_container(self):
        started = time.monotonic()
        await self.run_task(_sleep, timeout=2)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(len(self.socket.of("TASK_FAILED")), 1)
        self.assertEqual(self._containers(), [])

    async def test_warm_container_is_reused(self):
        await self.run_task(_add, 1, 2, keep_warm=60)
        self.assertEqual(self.result(), 3)
        [first] = self._containers()
        self.socket.messages.clear()
        await self.run_task(_add, 3, 4, task_id="live-task-2", keep_warm=60)
        self.assertEqual(self.result(), 7)
        self.assertEqual([c.id for c in self._containers()], [first.id])

    async def test_held_failure_can_be_inspected(self):
        await self.run_task(_divide, env={"FERELD_DEBUG_HOLD_SECONDS": "30"})
        await self.worker._debug_eval(self.socket, {"request_id": "r1", "task_id": "live-task", "expression": "numerator + 1"})
        [reply] = self.socket.of("DEBUG_RESPONSE")
        # The reply must be the value or a clear error, never silence.
        self.assertEqual((reply["status"], reply.get("result")), ("OK", "42"), reply)

    async def test_sandbox_applies_limits_and_is_removed(self):
        await self.worker._create_sandbox(self.socket, {
            "request_id": "r1", "sandbox_id": "live-sandbox", "image": IMAGE, "cpu": 0.5, "memory": "0.25g", "allow_network": False,
        })
        self.assertEqual(self.socket.messages[-1]["status"], "CREATED", self.socket.messages[-1])
        [container] = self._containers()
        host = container.attrs["HostConfig"]
        self.assertEqual((host["Memory"], host["NanoCpus"], host["NetworkMode"]), (256 * 1024 ** 2, 500_000_000, "none"))

        await self.worker._exec_sandbox(self.socket, {
            "request_id": "r2", "sandbox_id": "live-sandbox", "command": ["sh", "-c", "echo out; echo err >&2; exit 3"],
        })
        reply = self.socket.messages[-1]
        self.assertEqual((reply["exit_code"], reply["stdout"], reply["stderr"]), (3, "out\n", "err\n"))

        await self.worker._terminate_sandbox(self.socket, {"request_id": "r3", "sandbox_id": "live-sandbox"})
        self.assertEqual(self.socket.messages[-1]["status"], "TERMINATED")
        self.assertEqual(self._containers(), [])

    async def test_expired_sandbox_is_removed_on_use(self):
        await self.worker._create_sandbox(self.socket, {"request_id": "r1", "sandbox_id": "old", "image": IMAGE, "timeout": 0.01})
        await asyncio.sleep(0.05)
        await self.worker._exec_sandbox(self.socket, {"request_id": "r2", "sandbox_id": "old", "command": ["true"]})
        self.assertIn("expired", self.socket.messages[-1]["error"])
        self.assertEqual(self._containers(), [])

    async def test_missing_runtime_never_falls_back(self):
        await self.worker._create_sandbox(self.socket, {"request_id": "r1", "sandbox_id": "kata", "image": IMAGE, "runtime": "kata"})
        self.assertEqual(self.socket.messages[-1]["status"], "ERROR")
        self.assertEqual(self._containers(), [])


if __name__ == "__main__":
    unittest.main()
