"""Fail when a built wheel is missing the dashboard. Usage: python scripts/check_wheel.py dist/*.whl"""
import re
import sys
import zipfile

ROOT = "fereld_server/dist/"


def missing_files(path: str) -> list[str]:
    with zipfile.ZipFile(path) as wheel:
        names = set(wheel.namelist())
        index = ROOT + "index.html"
        if index not in names:
            return [index]
        assets = re.findall(r'(?:src|href)="[^"]*?/(assets/[^"]+)"', wheel.read(index).decode("utf-8"))
    if not assets:
        return [ROOT + "assets/*"]
    return [ROOT + name for name in assets if ROOT + name not in names]


def main(paths: list[str]) -> int:
    if not paths:
        print("No wheel given", file=sys.stderr)
        return 2
    failed = False
    for path in paths:
        missing = missing_files(path)
        failed = failed or bool(missing)
        print(f"{path}: " + ("missing " + ", ".join(missing) if missing else "dashboard included"))
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
