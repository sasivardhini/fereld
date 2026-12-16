"""
Regression test: functions defined in a script loaded by `fereld run` / `fereld deploy`
must be pickled by value, so a worker that cannot import the script can unpickle them.
"""

import base64
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

import cloudpickle

from fereld import cli
from fereld.function import RemoteFunction

SDK_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "sdk"))

SCRIPT = textwrap.dedent('''
    import fereld

    app = fereld.App("pickle-regression")
    OFFSET = 40

    def helper(x):
        return x + OFFSET

    @app.function()
    def compute(x: int = 2):
        return helper(x)

    @app.function(schedule=fereld.Period(seconds=60))
    def tick():
        return helper(2)

    @app.local_entrypoint()
    def main(x: int = 2):
        return compute.remote(x=x)
''')

UNPICKLE = textwrap.dedent('''
    import base64, sys, cloudpickle
    payload = cloudpickle.loads(base64.b64decode(sys.stdin.read()))
    fn = payload["func"] if isinstance(payload, dict) else payload
    print(fn(*payload.get("args", ()), **payload.get("kwargs", {})) if isinstance(payload, dict) else fn())
''')


def _unpickle_in_fresh_process(payload_b64: str) -> subprocess.CompletedProcess:
    # Fresh interpreter, cwd away from the script, only the SDK importable:
    # the script's module is neither on sys.path nor in sys.modules.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = SDK_DIR
    return subprocess.run(
        [sys.executable, "-c", UNPICKLE],
        input=payload_b64, capture_output=True, text=True,
        cwd=tempfile.gettempdir(), env=env, timeout=60,
    )


class CliScriptPicklingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.script = os.path.join(self.tmp.name, "pickle_regression_script.py")
        with open(self.script, "w") as f:
            f.write(SCRIPT)
        self._saved_path = list(sys.path)
        self._saved_modules = set(sys.modules)
        # Keep control-plane registration offline.
        self._urlopen = mock.patch("urllib.request.urlopen", side_effect=OSError("offline"))
        self._urlopen.start()

    def tearDown(self):
        self._urlopen.stop()
        sys.path[:] = self._saved_path
        for name in set(sys.modules) - self._saved_modules:
            if name.startswith(("fereld_run_", "fereld_deploy_")):
                mod = sys.modules.pop(name)
                try:
                    cloudpickle.unregister_pickle_by_value(mod)
                except ValueError:
                    pass
        self.tmp.cleanup()

    def _capture_remote(self, target, args=()):
        captured = {}

        def fake_remote(rf, *a, **kw):
            # Serialize exactly as RemoteFunction._submit_task does.
            captured["b64"] = base64.b64encode(cloudpickle.dumps({
                "func": rf.fn, "args": a, "kwargs": kw, "name": rf.name, "snapshot": rf.snapshot,
            })).decode()
            return None

        with mock.patch.object(RemoteFunction, "remote", fake_remote), \
             mock.patch("builtins.print"):
            cli.run_script(target, list(args))
        self.assertIn("b64", captured)
        return captured["b64"]

    def _assert_runs_remotely(self, payload_b64, expected):
        proc = _unpickle_in_fresh_process(payload_b64)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), str(expected))

    def test_run_function_target_unpickles_in_fresh_process(self):
        b64 = self._capture_remote(f"{self.script}::compute", ["--x", "5"])
        self._assert_runs_remotely(b64, 45)

    def test_run_local_entrypoint_unpickles_in_fresh_process(self):
        b64 = self._capture_remote(self.script, ["--x", "7"])
        self._assert_runs_remotely(b64, 47)

    def test_deploy_registered_payload_unpickles_in_fresh_process(self):
        with mock.patch("builtins.print"):
            cli.deploy_script(self.script)
        mod = sys.modules["fereld_deploy_pickle_regression_script"]
        b64 = mod.app.registered_crons["tick"]["payload_b64"]
        self._assert_runs_remotely(b64, 42)


if __name__ == "__main__":
    unittest.main()
