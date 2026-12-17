import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fereld.artifact import Artifact, _CHUNK_BYTES


class BoundedResponse(io.BytesIO):
    def read(self, size=-1):
        if not 0 < size <= _CHUNK_BYTES:
            raise AssertionError("Blob download must use bounded reads")
        return super().read(size)


class ArtifactStreamingSDKTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = b"x" * (_CHUNK_BYTES + 3)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.artifact = Artifact("model", "v1")

    def manifest(self, filename="weights.bin", sha=None, size=None):
        return {"manifest": {filename: {"sha256": sha or self.sha,
                                        "size_bytes": len(self.data) if size is None else size}}}

    def test_upload_sends_file_stream_and_explicit_length(self):
        path = self.root / "weights.bin"
        path.write_bytes(self.data)
        def request(req, timeout):
            if req.full_url.endswith("/check"):
                return io.BytesIO(b'{"exists": false}')
            if "/blobs/" in req.full_url:
                self.assertFalse(isinstance(req.data, bytes))
                self.assertEqual(req.get_header("Content-length"), str(len(self.data)))
                self.assertEqual(req.data.read(_CHUNK_BYTES), self.data[:_CHUNK_BYTES])
                self.assertEqual(req.data.read(_CHUNK_BYTES), self.data[_CHUNK_BYTES:])
                return io.BytesIO(json.dumps({"sha256": self.sha, "size_bytes": len(self.data)}).encode())
            self.assertTrue(req.full_url.endswith("/register"))
            return io.BytesIO(b"{}")
        with patch("fereld.artifact.urllib.request.urlopen", side_effect=request):
            self.assertEqual(self.artifact.upload_file(str(path))["sha256"], self.sha)

    def test_download_uses_bounded_reads(self):
        with patch.object(self.artifact, "manifest", return_value=self.manifest()):
            with patch("fereld.artifact.urllib.request.urlopen", return_value=BoundedResponse(self.data)):
                self.artifact.download(str(self.root))
        self.assertEqual((self.root / "weights.bin").read_bytes(), self.data)

    def test_corrupt_download_preserves_existing_file(self):
        path = self.root / "weights.bin"
        path.write_bytes(b"previous good file")
        with patch.object(self.artifact, "manifest", return_value=self.manifest()):
            with patch("fereld.artifact.urllib.request.urlopen", return_value=BoundedResponse(b"corrupt")):
                with self.assertRaises(ValueError):
                    self.artifact.download(str(self.root))
        self.assertEqual(path.read_bytes(), b"previous good file")
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_invalid_manifest_does_not_start_download(self):
        with patch.object(self.artifact, "manifest", return_value=self.manifest(filename="../escape")):
            with patch("fereld.artifact.urllib.request.urlopen") as network:
                with self.assertRaises(ValueError):
                    self.artifact.download(str(self.root))
                network.assert_not_called()

    def test_registration_failure_rolls_back_local_manifest(self):
        path = self.root / "weights.bin"
        path.write_bytes(self.data)
        with patch.object(self.artifact, "_upload_blob"):
            with patch.object(self.artifact, "_sync_manifest", side_effect=RuntimeError("offline")):
                with self.assertRaises(RuntimeError):
                    self.artifact.upload_file(str(path))
        self.assertEqual(self.artifact._manifest, {})
