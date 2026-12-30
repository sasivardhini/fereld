"""Every link between files in the documentation leads to a file that exists."""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWN = re.compile(r"https://github\.com/sasivardhini/fereld/(?:blob|tree)/main/")


class DocsLinksTests(unittest.TestCase):
    def test_links_lead_to_files(self):
        listed = subprocess.run(["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True)
        if listed.returncode or not listed.stdout:
            self.skipTest("Not a Git checkout")
        dead = []
        for page in listed.stdout.splitlines():
            for link in re.findall(r"\]\(([^)\s]+)\)", (ROOT / page).read_text(encoding="utf-8")):
                base = ROOT if OWN.match(link) else (ROOT / page).parent
                path = OWN.sub("", link).partition("#")[0]
                if path and not re.match(r"[a-z]+:", path) and not (base / path).exists():
                    dead.append(f"{page}: {link}")
        self.assertEqual(dead, [])


if __name__ == "__main__":
    unittest.main()
