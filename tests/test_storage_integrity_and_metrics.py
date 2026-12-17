import asyncio
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cloudpickle
from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from fereld import snapshot
from fereld.volume import Volume
from control_plane.routes import metrics, volumes


class SnapshotIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        p = patch.object(snapshot, "SNAPSHOT_DIR", tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def test_roundtrip_and_corrupt_payload(self):
        path = Path(snapshot.Snapshot.create("test", {"weights": [1, 2, 3]}))
        self.assertEqual(snapshot.Snapshot.restore("test"), {"weights": [1, 2, 3]})
        data = path.read_bytes()
        path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with self.assertRaisesRegex(ValueError, "checksum"):
            snapshot.Snapshot.restore("test")

    def test_failed_write_preserves_old_snapshot(self):
        path = Path(snapshot.Snapshot.create("test", 42))
        with patch.object(snapshot.cloudpickle, "dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                snapshot.Snapshot.create("test", 99)
        self.assertEqual(snapshot.Snapshot.restore("test"), 42)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_legacy_snapshot(self):
        with (self.root / "legacy.snap").open("wb") as stream:
            cloudpickle.dump({"snapshot_id": "legacy", "state": 7}, stream)
        self.assertEqual(snapshot.Snapshot.restore("legacy"), 7)

    def test_manual_volume_sync_is_explicitly_unsupported(self):
        volume = Volume.persisted("test")
        with self.assertRaises(NotImplementedError):
            volume.reload()
        with self.assertRaises(NotImplementedError):
            volume.commit()


class VolumeUploadIntegrityTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_and_rejected_upload_preserve_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "model"
            target.write_bytes(b"existing")

            class Request:
                async def stream(self):
                    yield b"partial"
                    raise ClientDisconnect()

            with patch.object(volumes, "_get_vol_path", return_value=str(target)), patch.object(volumes, "authorize_volume"):
                with self.assertRaises(HTTPException) as failure:
                    await volumes.upload_volume_file("test", Request(), "model", {"org_id": "test"})
                self.assertEqual(failure.exception.status_code, 400)
            self.assertEqual(target.read_bytes(), b"existing")
            self.assertEqual(list(Path(tmp).iterdir()), [target])

    async def test_successful_upload_replaces_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "model"
            target.write_bytes(b"existing")

            class Request:
                async def stream(self):
                    yield b"new"
                    yield b"data"

            with patch.object(volumes, "_get_vol_path", return_value=str(target)), patch.object(volumes, "authorize_volume"):
                result = await volumes.upload_volume_file("test", Request(), "model", {"org_id": "test"})
            self.assertEqual(result["size_bytes"], 7)
            self.assertEqual(target.read_bytes(), b"newdata")


class MetricsSemanticsTests(unittest.TestCase):
    def test_percentile_and_empty_population(self):
        self.assertTrue(math.isnan(metrics._percentile([], .95)))
        self.assertEqual(metrics._percentile([1, 2, 3, 4], .5), 2)

    def test_metrics_are_escaped_and_have_no_fake_latency(self):
        worker = SimpleNamespace(worker_id="worker-one", region='test"region', active_tasks=0,
                                 max_containers=2, last_heartbeat=90,
                                 gpus=[{"name": "GPU", "memory_mb": 1024}] * 2)
        with patch.object(metrics.state, "tasks", {}), patch.object(metrics.state, "workers", {"worker": worker}), patch.object(metrics.Database, "get_compute_summary", return_value={}), patch.object(metrics.Database, "list_workflows", return_value=[]), patch.object(metrics.time, "time", return_value=100):
            body = asyncio.run(metrics.get_prometheus_metrics()).body.decode()
        self.assertIn("fereld_task_duration_samples 0", body)
        self.assertIn('quantile="0.95"} NaN', body)
        self.assertIn("# TYPE fereld_tasks_total gauge", body)
        self.assertIn("# TYPE fereld_workflows_total gauge", body)
        self.assertIn('fereld_worker_heartbeat_age_seconds{worker="worker-one",region="test\\"region"} 10.000', body)
        self.assertNotIn("fereld_worker_ping_ms", body)
        self.assertIn('device="0"', body)
        self.assertIn('device="1"', body)
