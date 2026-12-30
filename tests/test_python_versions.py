"""Functions run on the caller's Python version, and the SDK loads in a container that has only the standard library."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import cloudpickle

import fereld
from fereld.config import Config
from fereld.image import python_mismatch

ROOT = Path(__file__).resolve().parents[1]
LOCAL = f"{sys.version_info.major}.{sys.version_info.minor}"


class PythonVersionTests(unittest.TestCase):
    def test_every_default_image_matches_the_caller(self):
        app = fereld.App("versions")

        @app.function()
        def plain():
            return 1

        self.assertEqual(plain.image, f"python:{LOCAL}-slim")
        self.assertEqual(fereld.Image.debian_slim().base_image, f"python:{LOCAL}-slim")

    def test_a_different_python_image_gives_a_warning(self):
        other = "3.9" if LOCAL != "3.9" else "3.8"
        for image in (f"python:{other}-slim", f"docker.io/library/python:{other}", fereld.Image.debian_slim(other).pip_install("six")):
            self.assertIn(f"Python {other}", python_mismatch(image))
        for image in (f"python:{LOCAL}", f"python:{LOCAL}.1-slim", "ubuntu:24.04", "myregistry/python:3.1-custom", "python:latest"):
            self.assertIsNone(python_mismatch(image), image)
        app, err = fereld.App("versions"), io.StringIO()
        with contextlib.redirect_stderr(err):
            app.function(image=f"python:{other}-slim")(lambda: 1)
        self.assertIn("Leave out image=", err.getvalue())

    def test_the_sdk_loads_with_only_the_standard_library(self):
        code = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] not in sys.stdlib_module_names | {"fereld", "cloudpickle"}:
            raise ModuleNotFoundError(name)
sys.meta_path.insert(0, Block())
import fereld
fereld.Queue.from_name("q"); fereld.Dict.from_name("d")
"""
        path = os.pathsep.join([str(ROOT / "sdk"), str(Path(cloudpickle.__file__).parents[1])])
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={**os.environ, "PYTHONPATH": path})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_commands_find_a_local_server_on_another_port(self):
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "FERELD_HOME": f"{home}/local"}
            with patch.dict(os.environ, env):
                os.environ.pop("FERELD_CONTROL_PLANE_URL", None)
                self.assertEqual(Config().control_plane_url, "http://localhost:8080")
                (Path(home) / "local").mkdir()
                (Path(home) / "local" / "url").write_text("http://127.0.0.1:18611")
                self.assertEqual(Config().control_plane_url, "http://127.0.0.1:18611")
                # An explicit address wins, and a file cannot send a local key to another host.
                with patch.dict(os.environ, {"FERELD_CONTROL_PLANE_URL": "https://example.com"}):
                    self.assertEqual(Config().control_plane_url, "https://example.com")
                (Path(home) / "local" / "url").write_text("https://example.com")
                self.assertEqual(Config().control_plane_url, "http://localhost:8080")


if __name__ == "__main__":
    unittest.main()
