"""A task's CPU and memory limits are applied or the task fails, and discarded containers never leak."""

import unittest
from unittest.mock import MagicMock

import docker

from agent.worker import FereldWorker
from agent.worker_files import _discard_container


class ResourceLimitTests(unittest.TestCase):
    def limits(self, cpu=None, memory=None):
        return FereldWorker._build_resource_kwargs(cpu, memory)

    def test_memory_sizes(self):
        cases = {
            512: "512m", "512": "512m", "512MiB": "512m", "2g": "2g", "2 GB": "2g", "64k": "64k", "1048576b": "1048576b",
            # These used to be truncated to 1g and 0g. Docker treats 0 as unlimited.
            "1.5g": "1536m", "0.5g": "512m",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(self.limits(memory=value)["mem_limit"], expected)

    def test_cpu_counts(self):
        self.assertEqual(self.limits(cpu=0.5)["nano_cpus"], 500_000_000)
        self.assertEqual(self.limits(cpu="2")["nano_cpus"], 2_000_000_000)

    def test_unusable_limits_fail_instead_of_running_without_one(self):
        for memory in ("lots", "", 0, "0g", "-1g", "10t", "nan"):
            with self.subTest(memory=memory), self.assertRaisesRegex(ValueError, "memory limit"):
                self.limits(memory=memory)
        for cpu in ("many", 0, -1, "nan", "inf", [2]):
            with self.subTest(cpu=cpu), self.assertRaisesRegex(ValueError, "CPU limit"):
                self.limits(cpu=cpu)

    def test_isolation_defaults_are_kept_without_limits(self):
        kwargs = FereldWorker._build_resource_kwargs(None, None, allow_network=False)
        self.assertEqual(kwargs["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(kwargs["network_mode"], "none")
        self.assertNotIn("mem_limit", kwargs)

    def test_limits_the_daemon_would_ignore_are_refused(self):
        worker = FereldWorker.__new__(FereldWorker)
        worker.docker_client = MagicMock()
        worker.docker_client.info.return_value = {"CPUCfsQuota": False, "MemoryLimit": False}
        for cpu, memory, name in ((1, None, "CPU"), (None, "64m", "memory")):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, f"cannot enforce {name} limits"):
                worker._require_limit_support(cpu, memory)
        worker._require_limit_support(None, None)
        worker.docker_client.info.return_value = {"CPUCfsQuota": True, "MemoryLimit": True}
        worker._require_limit_support(1, "64m")


class DiscardContainerTests(unittest.TestCase):
    def test_failed_stop_still_removes(self):
        container = MagicMock()
        container.stop.side_effect = docker.errors.APIError("stop timed out")
        self.assertTrue(_discard_container(container))
        container.remove.assert_called_once_with(force=True)

    def test_missing_container_counts_as_removed(self):
        container = MagicMock()
        container.stop.side_effect = docker.errors.NotFound("gone")
        self.assertTrue(_discard_container(container))
        container.remove.assert_not_called()

    def test_failed_removal_is_reported(self):
        container = MagicMock()
        container.remove.side_effect = docker.errors.APIError("device busy")
        self.assertFalse(_discard_container(container))


if __name__ == "__main__":
    unittest.main()
