"""
OpenModal Regression Test Runner
Executes all 30 verified example scripts sequentially and generates a consolidated report table.
"""

import os
import sys
import time
import subprocess
import glob

def run_regression_suite(pattern: str = "*", stop_on_fail: bool = False) -> bool:
    examples_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "examples"))
    script_files = sorted(glob.glob(os.path.join(examples_dir, f"{pattern}.py")))
    # Filter out __init__ or cache files
    script_files = [f for f in script_files if not os.path.basename(f).startswith("__")]

    if not script_files:
        print(f"❌ No test scripts found matching pattern '{pattern}' in {examples_dir}")
        return False

    print("=" * 82)
    print("⚡ OpenModal Automated Regression Test Suite")
    print("=" * 82)
    print(f"{'#':<4} {'TEST SCRIPT':<40} {'DURATION':<12} {'RESULT'}")
    print("-" * 82)

    total_start = time.time()
    results = []

    for idx, script_path in enumerate(script_files, 1):
        script_name = os.path.basename(script_path)
        start = time.time()
        res = subprocess.run(
            [sys.executable, script_path],
            capture_output=True,
            text=True
        )
        elapsed = round(time.time() - start, 2)
        passed = (res.returncode == 0)
        results.append((script_name, elapsed, passed, res.stderr or res.stdout))

        status_str = "\033[32m✔ PASS\033[0m" if passed else "\033[31m✖ FAIL\033[0m"
        print(f"[{idx:02d}] {script_name:<40} {elapsed:>6.2f}s     {status_str}", flush=True)

        if not passed and stop_on_fail:
            print("\n\033[31m[Test Failure Detail]:\033[0m")
            print(res.stderr or res.stdout)
            break

    total_duration = round(time.time() - total_start, 2)
    passed_count = sum(1 for r in results if r[2])
    total_count = len(results)
    rate = (passed_count / total_count * 100) if total_count > 0 else 0

    print("-" * 82)
    rate_color = "\033[32m" if passed_count == total_count else "\033[31m"
    print(f"Summary: {rate_color}{passed_count} / {total_count} Passed ({rate:.1f}% Success Rate)\033[0m in {total_duration}s")
    print("=" * 82)

    failed = [r for r in results if not r[2]]
    if failed:
        print("\n\033[31m" + "=" * 82)
        print("❌ FAILED TEST DETAILS:")
        print("=" * 82 + "\033[0m")
        for sname, dur, _, output in failed:
            print(f"\n\033[1m[{sname}] (Duration: {dur}s):\033[0m")
            print(output.strip() or "(No output captured)")
            print("-" * 82)

    return passed_count == total_count

if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    pat = args[0] if args else "*"
    stop = "--stop-on-fail" in sys.argv
    success = run_regression_suite(pattern=pat, stop_on_fail=stop)
    sys.exit(0 if success else 1)
