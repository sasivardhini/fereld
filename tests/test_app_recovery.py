"""Unit tests for whole-application backup preconditions (fereld.recovery)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))

from fereld import recovery  # noqa: E402

DIRECTORY = Path("/state/hosting/abc/shop")
MANIFEST = "deploy/compose.yaml"
HARDENING = DIRECTORY / "compose.fereld-override.yaml"
CURRENT = f"{DIRECTORY}/releases/{'a' * 32}/{MANIFEST}"
EARLIER = f"{DIRECTORY}/releases/{'b' * 32}/{MANIFEST}"


class ReleaseFilesTest(unittest.TestCase):
    def check(self, label):
        return recovery._release_files(label, DIRECTORY, MANIFEST, HARDENING)

    def test_current_release_with_and_without_hardening(self):
        self.assertFalse(self.check(CURRENT))
        self.assertTrue(self.check(f"{CURRENT},{HARDENING}"))

    def test_unchanged_container_from_an_earlier_release_is_accepted(self):
        # Regression: after a redeploy that left the database container alone,
        # `fereld host backup` refused every backup of the project.
        self.assertTrue(self.check(f"{EARLIER},{HARDENING}"))
        self.assertFalse(self.check(EARLIER))

    def test_foreign_or_altered_files_are_rejected(self):
        for label in (
            "/srv/other/compose.yaml",
            f"{DIRECTORY}/releases/{'a' * 32}/other.yaml",
            f"/state/hosting/abc/other/releases/{'a' * 32}/{MANIFEST}",
            f"{DIRECTORY}/releases/not-a-release/{MANIFEST}",
            f"{CURRENT},/tmp/extra.yaml",
            f"{CURRENT},/tmp/extra.yaml,{HARDENING}",
            "",
        ):
            with self.assertRaises(ValueError, msg=label):
                self.check(label)


if __name__ == "__main__":
    unittest.main()
