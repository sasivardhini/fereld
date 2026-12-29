import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.check_wheel import missing_files

INDEX = '<script src="/dashboard/assets/app.js"></script><link href="./assets/app.css">'


class WheelContentsTests(unittest.TestCase):
    def missing(self, files):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.whl"
            with zipfile.ZipFile(path, "w") as wheel:
                for name, body in files.items():
                    wheel.writestr("fereld_server/" + name, body)
            return missing_files(str(path))

    def test_wheel_without_dashboard_is_refused(self):
        self.assertEqual(self.missing({"main.py": ""}), ["fereld_server/dist/index.html"])

    def test_every_asset_the_page_loads_is_required(self):
        files = {"dist/index.html": INDEX, "dist/assets/app.js": ""}
        self.assertEqual(self.missing(files), ["fereld_server/dist/assets/app.css"])
        self.assertEqual(self.missing({**files, "dist/assets/app.css": ""}), [])


if __name__ == "__main__":
    unittest.main()
