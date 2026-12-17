import sys
import unittest

from scripts.qualify_fereld_gpu import check_result


class QualificationEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.result = {
            "container": True, "cuda_available": True, "device_count": 1,
            "value": 32.0, "device_name": "Test GPU", "cuda_version": "12.4",
            "python_minor": f"{sys.version_info.major}.{sys.version_info.minor}",
        }
        self.task = {"status": "COMPLETED", "worker_id": "worker-a", "region": "qual", "image": "trusted-image", "gpu": True}

    def check(self):
        return check_result(self.result, self.task, "worker-a", "qual", "trusted-image")

    def test_complete_evidence(self):
        self.assertTrue(self.check())

    def test_rejects_missing_container_cuda_or_wrong_result(self):
        for key, wrong in (("container", False), ("cuda_available", False), ("device_count", 2), ("value", 31.0), ("device_name", ""), ("cuda_version", None), ("python_minor", "0.0")):
            with self.subTest(key=key):
                original = self.result[key]
                self.result[key] = wrong
                self.assertFalse(self.check())
                self.result[key] = original

    def test_rejects_wrong_dispatch_metadata(self):
        for key, wrong in (("status", "RUNNING"), ("worker_id", "other"), ("region", "other"), ("image", "other"), ("gpu", False)):
            with self.subTest(key=key):
                original = self.task[key]
                self.task[key] = wrong
                self.assertFalse(self.check())
                self.task[key] = original
