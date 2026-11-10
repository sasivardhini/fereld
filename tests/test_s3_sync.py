import os
import shutil
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from agent.s3_sync import sync_volume_down, sync_volume_up

class TestS3Sync(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp(prefix="openmodal_test_s3_")

    def tearDown(self):
        shutil.rmtree(self.test_dir, ignore_errors=True)

    @patch("agent.s3_sync.get_s3_client")
    def test_sync_volume_down(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        # Mock list_objects_v2 paginator
        paginator = MagicMock()
        paginator.paginate.return_value = [{
            "Contents": [
                {"Key": "models/weights.bin", "Size": 128},
                {"Key": "models/config.json", "Size": 64}
            ]
        }]
        mock_client.get_paginator.return_value = paginator

        # Mock download_file
        def fake_download(bucket, key, local_path):
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            with open(local_path, "wb") as f:
                f.write(b"x" * 64)

        mock_client.download_file.side_effect = fake_download

        vol_cfg = {
            "name": "my-vol",
            "s3_bucket": "test-bucket",
            "s3_prefix": "models"
        }

        downloaded = sync_volume_down(vol_cfg, self.test_dir)
        self.assertEqual(downloaded, 2)
        self.assertTrue(os.path.exists(os.path.join(self.test_dir, "weights.bin")))
        self.assertTrue(os.path.exists(os.path.join(self.test_dir, "config.json")))

    @patch("agent.s3_sync.get_s3_client")
    def test_sync_volume_up(self, mock_get_client):
        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        # Create local test files
        with open(os.path.join(self.test_dir, "checkpoint_1.pt"), "w") as f:
            f.write("weights-v1")
        with open(os.path.join(self.test_dir, "logs.txt"), "w") as f:
            f.write("epoch 1 complete")

        vol_cfg = {
            "name": "my-vol",
            "s3_bucket": "test-bucket",
            "s3_prefix": "models"
        }

        uploaded = sync_volume_up(vol_cfg, self.test_dir)
        self.assertEqual(uploaded, 2)
        self.assertEqual(mock_client.upload_file.call_count, 2)

if __name__ == "__main__":
    unittest.main()

