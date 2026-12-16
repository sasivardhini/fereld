import os
import socket
import unittest
from unittest.mock import MagicMock, patch

from agent.worker import FereldWorker


def _worker(worker_id="node-a", instance_id="inst-now"):
    w = object.__new__(FereldWorker)
    w.worker_id = worker_id
    w.instance_id = instance_id
    w.docker_client = MagicMock()
    return w


def _container(name, labels):
    c = MagicMock()
    c.name = name
    c.labels = labels
    return c


class OrphanContainerTests(unittest.TestCase):
    def test_labels_identify_worker_instance(self):
        labels = _worker()._container_labels("task")
        self.assertEqual(labels["fereld.managed"], "true")
        self.assertEqual(labels["fereld.kind"], "task")
        self.assertEqual(labels["fereld.worker_id"], "node-a")
        self.assertEqual(labels["fereld.worker_instance"], "inst-now")
        self.assertEqual(labels["fereld.worker_pid"], str(os.getpid()))

    def test_reaps_only_leftovers(self):
        w = _worker()
        host = socket.gethostname()
        mine_now = _container("current", {"fereld.managed": "true", "fereld.worker_id": "node-a", "fereld.worker_instance": "inst-now"})
        mine_before = _container("previous-run", {"fereld.managed": "true", "fereld.worker_id": "node-a", "fereld.worker_instance": "inst-old"})
        dead_local = _container("dead-local", {"fereld.managed": "true", "fereld.worker_id": "node-x", "fereld.worker_instance": "i",
                                               "fereld.worker_host": host, "fereld.worker_pid": "999999999"})
        live_local = _container("live-local", {"fereld.managed": "true", "fereld.worker_id": "node-y", "fereld.worker_instance": "i",
                                               "fereld.worker_host": host, "fereld.worker_pid": str(os.getpid())})
        other_host = _container("other-host", {"fereld.managed": "true", "fereld.worker_id": "node-z", "fereld.worker_instance": "i",
                                               "fereld.worker_host": "elsewhere", "fereld.worker_pid": "1"})
        w.docker_client.containers.list.return_value = [mine_now, mine_before, dead_local, live_local, other_host]

        removed = w.reap_orphaned_containers()

        self.assertEqual(sorted(removed), ["dead-local", "previous-run"])
        mine_before.remove.assert_called_once_with(force=True)
        dead_local.remove.assert_called_once_with(force=True)
        for c in (mine_now, live_local, other_host):
            c.remove.assert_not_called()
        w.docker_client.containers.list.assert_called_once_with(all=True, filters={"label": "fereld.managed=true"})

    def test_can_be_disabled(self):
        w = _worker()
        with patch.dict(os.environ, {"FERELD_REAP_ORPHANS": "0"}):
            self.assertEqual(w.reap_orphaned_containers(), [])
        w.docker_client.containers.list.assert_not_called()

    def test_removal_failure_does_not_stop_cleanup(self):
        w = _worker()
        bad = _container("bad", {"fereld.managed": "true", "fereld.worker_id": "node-a", "fereld.worker_instance": "old"})
        bad.remove.side_effect = RuntimeError("busy")
        good = _container("good", {"fereld.managed": "true", "fereld.worker_id": "node-a", "fereld.worker_instance": "old"})
        w.docker_client.containers.list.return_value = [bad, good]
        self.assertEqual(w.reap_orphaned_containers(), ["good"])


class LiveDockerOrphanTest(unittest.TestCase):
    def test_real_container_left_by_previous_run_is_removed(self):
        try:
            import docker
            client = docker.from_env()
            client.ping()
            client.images.get("python:3.10-slim")
        except Exception:
            if os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1":
                raise
            self.skipTest("Docker with python:3.10-slim not available")
        w = _worker(worker_id="node-orphan-test", instance_id="new")
        w.docker_client = client
        old = _worker(worker_id="node-orphan-test", instance_id="old")
        c = client.containers.run("python:3.10-slim", ["sleep", "60"], detach=True, labels=old._container_labels("task"))
        try:
            removed = w.reap_orphaned_containers()
            self.assertIn(c.name, removed)
            with self.assertRaises(docker.errors.NotFound):
                client.containers.get(c.id)
        finally:
            try:
                c.remove(force=True)
            except Exception:
                pass


if __name__ == "__main__":
    unittest.main()
