"""Behavioral tests for all 10 Core Compute Engine capabilities."""
from __future__ import annotations

import base64
import io
import json
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fereld  # noqa: E402
from agent.worker_files import _mount_member  # noqa: E402
from fereld.cls import enter, exit, method  # noqa: E402
from fereld.function import FunctionCall  # noqa: E402


class CoreComputeEngineTests(unittest.TestCase):
    def test_remote_function_local_and_payload_resources_and_timeouts(self):
        app = fereld.App("core-compute-app")

        @app.function(cpu=2.5, memory="4GiB", timeout=420, image="python:3.11-slim")
        def compute(x: int, factor: int = 3) -> int:
            return x * factor

        self.assertEqual(compute.local(7, factor=4), 28)
        self.assertEqual(compute.cpu, 2.5)
        self.assertEqual(compute.memory, "4GiB")
        self.assertEqual(compute.timeout, 420)
        self.assertEqual(compute.image, "python:3.11-slim")

        captured = {}

        def _fake_submit(self_fn, *args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return "t-123"

        async def _fake_get_async(self_call, timeout=None):
            return 21

        with (
            patch.object(type(compute), "_submit_task", _fake_submit),
            patch.object(FunctionCall, "get_async", _fake_get_async),
        ):
            self.assertEqual(compute.remote(7), 21)
            self.assertEqual(captured["args"], (7,))

    def test_map_starmap_spawn_and_gather_ordering_and_empty_inputs(self):
        app = fereld.App("parallel-app")

        @app.function(cpu=1.0)
        def add(a: int, b: int = 1) -> int:
            return a + b

        self.assertEqual(add.map([]), [])
        self.assertEqual(add.starmap([]), [])
        self.assertEqual(fereld.gather(), [])

        async def _fake_exec_async(item, *rest):
            if rest:
                return item + rest[0]
            return item * 2

        with patch.object(add, "_execute_remote_async", side_effect=_fake_exec_async):
            self.assertEqual(add.map([3, 1, 4]), [6, 2, 8])
            self.assertEqual(add.starmap([(2, 5), (10, 20)]), [7, 30])

        c1 = FunctionCall("t-1", "parallel-app", "add")
        c2 = FunctionCall("t-2", "parallel-app", "add")

        async def _get_1(timeout=None):
            return "first"

        async def _get_2(timeout=None):
            return "second"

        with (
            patch.object(c1, "get_async", side_effect=_get_1),
            patch.object(c2, "get_async", side_effect=_get_2),
        ):
            self.assertEqual(fereld.gather(c1, c2, timeout=5.0), ["first", "second"])

    def test_container_image_configuration_and_deterministic_tags(self):
        img_a = (
            fereld.Image.debian_slim("3.11")
            .apt_install("git")
            .pip_install("numpy", "torch")
            .run_commands("mkdir -p /app")
            .env({"APP_ENV": "prod"})
        )
        img_b = (
            fereld.Image.debian_slim("3.11")
            .apt_install("git")
            .pip_install("numpy", "torch")
            .run_commands("mkdir -p /app")
            .env({"APP_ENV": "prod"})
        )
        self.assertEqual(img_a.tag, img_b.tag)
        self.assertTrue(img_a.tag.startswith("fereld-cache:"))

        dockerfile = img_a.to_dockerfile()
        self.assertIn("FROM python:3.11-slim", dockerfile)
        self.assertIn("apt-get install -y --no-install-recommends git", dockerfile)
        self.assertIn("pip install --no-cache-dir numpy torch", dockerfile)
        self.assertIn('ENV APP_ENV="prod"', dockerfile)

        def _bake(val: int):
            return val

        img_bf = img_a.run_function(_bake, 99)
        self.assertIn("cloudpickle", img_bf.pip_packages)
        self.assertEqual(len(img_bf.build_functions), 1)

        with tempfile.TemporaryDirectory() as tmpdir:
            df_path = Path(tmpdir) / "Dockerfile"
            df_path.write_text("FROM alpine:3.19\nRUN echo hi\n")
            custom = fereld.Image.from_dockerfile(str(df_path))
            self.assertIn("FROM alpine:3.19", custom.to_dockerfile())

    def test_file_and_directory_mounts_and_tar_slip_protection(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / "a.py").write_text("print('a')")
            sub = root / "sub"
            sub.mkdir()
            (sub / "b.py").write_text("print('b')")

            m_rec = fereld.Mount.from_local_dir(str(root), "/workspace/src", recursive=True)
            self.assertEqual(m_rec.file_count, 2)

            m_flat = fereld.Mount.from_local_dir(str(root), "/workspace/flat", recursive=False)
            self.assertEqual(m_flat.file_count, 1)

            m_file = fereld.Mount.from_local_file(str(root / "a.py"), "/workspace/single")
            self.assertEqual(m_file.file_count, 1)

            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(m_rec.tar_b64)), mode="r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("a.py", names)
                self.assertIn("sub/b.py", names)

            with self.assertRaises(ValueError):
                fereld.Mount.from_local_dir(str(root), "/workspace/../escape")
            with self.assertRaises(ValueError):
                fereld.Mount.from_local_file(str(root / "a.py"), "")

            evil = tarfile.TarInfo("../evil.txt")
            evil.type = tarfile.REGTYPE
            with self.assertRaises(tarfile.FilterError):
                _mount_member(evil, "/tmp/ws")

            sym = tarfile.TarInfo("link")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            with self.assertRaises(tarfile.FilterError):
                _mount_member(sym, "/tmp/ws")

    def test_stateful_class_lifecycle_decorators_and_cleanup_on_error(self):
        events = []
        app = fereld.App("cls-lifecycle-app")

        @app.cls(cpu=1.0, memory="512MiB", timeout=60)
        class WorkerModel:
            def __init__(self, prefix: str):
                self.prefix = prefix
                events.append(("init", prefix))

            @enter()
            def load(self):
                events.append(("enter", self.prefix))

            @method()
            def predict(self, text: str) -> str:
                events.append(("predict", text))
                if text == "boom":
                    raise RuntimeError("inference error")
                return f"{self.prefix}:{text}"

            @exit()
            def teardown(self):
                events.append(("exit", self.prefix))

        inst = WorkerModel("v1")
        self.assertEqual(inst.predict.local("hello"), "v1:hello")
        self.assertEqual(
            events,
            [("init", "v1"), ("enter", "v1"), ("predict", "hello"), ("exit", "v1")],
        )

        # @exit() must still execute when target method raises
        events.clear()
        with self.assertRaisesRegex(RuntimeError, "inference error"):
            inst.predict.local("boom")
        self.assertEqual(
            events,
            [("init", "v1"), ("enter", "v1"), ("predict", "boom"), ("exit", "v1")],
        )

        # Missing or dunder attributes must raise AttributeError rather than creating bogus RemoteFunction
        with self.assertRaises(AttributeError):
            _ = inst.nonexistent_method
        with self.assertRaises(AttributeError):
            _ = inst.__wrapped__

        # JSON dict export sanity
        payload = json.dumps(fereld.Image.debian_slim().to_dict())
        self.assertIn(f"python:{sys.version_info.major}.{sys.version_info.minor}-slim", payload)


if __name__ == "__main__":
    unittest.main()
