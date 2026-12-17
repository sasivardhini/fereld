import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException
from starlette.requests import ClientDisconnect

from control_plane.routes import artifacts


class ChunkedRequest:
    def __init__(self, chunks, disconnect=False):
        self.chunks = chunks
        self.disconnect = disconnect

    async def stream(self):
        for chunk in self.chunks:
            yield chunk
        if self.disconnect:
            raise ClientDisconnect()

    async def body(self):
        raise AssertionError("Upload must not buffer the request body")


class ArtifactUploadStreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        for target, value in [
            ("BLOBS_DIR", str(self.directory)),
        ]:
            p = patch.object(artifacts, target, value)
            p.start()
            self.addCleanup(p.stop)
        env = patch.dict(os.environ, {"FERELD_MAX_REQUEST_BYTES": "8"})
        env.start()
        self.addCleanup(env.stop)
        get_patcher = patch.object(artifacts.Database, "get_artifact_blob", return_value=None)
        self.get_blob = get_patcher.start()
        self.addCleanup(get_patcher.stop)
        save_patcher = patch.object(artifacts.Database, "save_artifact_blob")
        self.save_blob = save_patcher.start()
        self.addCleanup(save_patcher.stop)
        self.auth = {"org_id": "test-org"}

    async def test_valid_chunks(self):
        data = b"abcdefgh"
        sha = hashlib.sha256(data).hexdigest()
        result = await artifacts.upload_blob(sha, ChunkedRequest([b"abc", b"defgh"]), self.auth)
        self.assertEqual(result["size_bytes"], 8)
        self.assertEqual((self.directory / sha).read_bytes(), data)
        self.save_blob.assert_called_once_with(sha, 8, str(self.directory / sha), "test-org")

    async def test_oversize_without_content_length(self):
        with self.assertRaises(HTTPException) as raised:
            await artifacts.upload_blob("a" * 64, ChunkedRequest([b"12345", b"6789"]), self.auth)
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.save_blob.assert_not_called()

    async def test_bad_digest_even_when_deduplicated(self):
        sha = hashlib.sha256(b"good").hexdigest()
        (self.directory / sha).write_bytes(b"good")
        self.get_blob.return_value = {"size_bytes": 4}
        with self.assertRaises(HTTPException) as raised:
            await artifacts.upload_blob(sha, ChunkedRequest([b"bad"]), self.auth)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(list(self.directory.iterdir()), [self.directory / sha])
        self.assertEqual((self.directory / sha).read_bytes(), b"good")
        self.save_blob.assert_not_called()

    async def test_interrupted_upload(self):
        with self.assertRaises(HTTPException) as raised:
            await artifacts.upload_blob("b" * 64, ChunkedRequest([b"abc"], disconnect=True), self.auth)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(list(self.directory.iterdir()), [])
        self.save_blob.assert_not_called()

    async def test_valid_deduplication(self):
        sha = hashlib.sha256(b"good").hexdigest()
        (self.directory / sha).write_bytes(b"good")
        self.get_blob.return_value = {"size_bytes": 4}
        result = await artifacts.upload_blob(sha, ChunkedRequest([b"good"]), self.auth)
        self.assertTrue(result["deduplicated"])
        self.assertEqual(list(self.directory.iterdir()), [self.directory / sha])
        self.save_blob.assert_not_called()
