"""Files on a shared volume, while a task that can write there tries to reach the server's own files."""
import asyncio
import os
import random
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from control_plane import volume_access
from control_plane.routes import volumes

AUTH = {"org_id": "a"}


class Upload:
    def __init__(self, data):
        self.data = data

    async def stream(self):
        yield self.data


class VolumeFileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.volume, self.server = root / "volumes" / "vol", root / "server"
        self.volume.mkdir(parents=True)
        self.server.mkdir()
        (self.server / "f").write_text("SERVER")
        for change in (patch.object(volume_access, "VOLUMES_DIR", root / "volumes"), patch.object(volumes, "authorize_volume")):
            change.start()
            self.addCleanup(change.stop)

    def read(self, path):
        response = volumes.download_volume_file("vol", path, AUTH)
        with response.stream as stream:
            return stream.read()

    def upload(self, path, data):
        return asyncio.run(volumes.upload_volume_file("vol", Upload(data), path, AUTH))

    def names(self, path=""):
        return [entry["name"] for entry in asyncio.run(volumes.list_volume_files("vol", path, AUTH))["files"]]

    def delete(self, path):
        return asyncio.run(volumes.delete_volume_file("vol", path, AUTH))

    def status(self, call, *args):
        with self.assertRaises(HTTPException) as caught:
            call(*args)
        return caught.exception.status_code

    def test_everyday_use(self):
        self.upload("a/b/f", b"one")
        os.chmod(self.volume / "a/b/f", 0o640)
        self.upload("a/b/f", b"two")
        self.assertEqual(self.read("/a/b/f"), b"two")
        self.assertEqual((self.volume / "a/b/f").stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.names(), self.names("a/b"), self.names("missing")), (["a"], ["f"], []))
        (self.volume / "a/out").symlink_to(self.server)
        (self.volume / "a/dangling").symlink_to("nowhere")
        self.assertEqual(self.names("a"), ["b", "out", "dangling"])
        self.delete("a")
        self.assertEqual(self.names(), [])
        self.assertEqual((self.server / "f").read_text(), "SERVER")
        self.assertEqual([self.status(self.read, "a"), self.status(self.delete, "a")], [404, 404])

    def test_links_out_of_the_volume_are_refused(self):
        (self.volume / "out").symlink_to(self.server)
        for call in (self.read, self.names, self.delete, lambda path: self.upload(path, b"x")):
            self.assertEqual(self.status(call, "out/f"), 400)

    def test_a_pipe_or_folder_is_not_a_file(self):
        os.mkfifo(self.volume / "pipe")
        (self.volume / "folder").mkdir()
        started = time.monotonic()
        self.assertEqual([self.status(self.read, "pipe"), self.status(self.read, "folder")], [404, 404])
        self.assertLess(time.monotonic() - started, 2)

    def test_a_folder_swapped_for_a_link_after_the_check(self):
        checked = volumes.volume_path
        for call in (self.read, self.names, self.delete, lambda path: self.upload(path, b"x")):
            (self.volume / "sub").mkdir()
            (self.volume / "sub/f").write_text("mine")

            def swap(name, path=""):
                target = checked(name, path)
                if path:
                    (self.volume / "sub").rename(self.volume / f"old{random.random()}")
                    (self.volume / "sub").symlink_to(self.server)
                return target

            with patch.object(volumes, "volume_path", swap):
                self.assertIn(self.status(call, "sub/f"), (400, 404, 500))
            self.assertEqual({path.name: path.read_text() for path in self.server.iterdir()}, {"f": "SERVER"})
            (self.volume / "sub").unlink()

    def test_random_swaps_never_reach_the_server_files(self):
        (self.volume / "real").mkdir()
        (self.volume / "real/f").write_text("mine")
        done = threading.Event()

        def attack():
            link, spare = self.volume / "sub", self.volume / "spare"
            targets = [self.volume / "real", self.server]
            while not done.is_set():
                for target in targets:
                    spare.symlink_to(target)
                    os.replace(spare, link)

        attacker = threading.Thread(target=attack)
        attacker.start()
        reads = 0
        try:
            stop = time.monotonic() + 2
            while time.monotonic() < stop:
                try:
                    self.assertEqual(self.read("sub/f"), b"mine")
                    reads += 1
                except HTTPException:
                    pass
        finally:
            done.set()
            attacker.join()
        self.assertGreater(reads, 0)


if __name__ == "__main__":
    unittest.main()
