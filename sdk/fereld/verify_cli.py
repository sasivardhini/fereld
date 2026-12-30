"""Arguments and handler for `fereld verify-ai`, also installed alone as `fereld-verify`."""
from __future__ import annotations

import argparse
import json
import os
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import yaml

from .ai_reliability import _http_transport, load_ai_suite, render_ai_verification_report, verify_ai_suite, write_evidence


def add_verify_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("suite", nargs="?", help="Path to AI verification suite YAML/JSON file")
    parser.add_argument("--demo", action="store_true", help="Check two releases of a small built-in assistant, with no setup")
    approval = parser.add_mutually_exclusive_group()
    approval.add_argument("--baseline", help="Require a previously reviewed contract")
    approval.add_argument("--approve-baseline", help="Create a new approval after all checks pass")
    parser.add_argument("--metrics-out", help="Write Prometheus textfile metrics")
    parser.add_argument("--repeat", type=int, help="Repeat every case in order and block drift")
    parser.add_argument("--release", help="Public release identifier")
    parser.add_argument("--json", action="store_true", help="Output report as JSON")
    parser.add_argument("--html", action="store_true", help="Output HTML report")
    parser.add_argument("--out", default="", help="Optional output file path")
    parser.add_argument("--history-dir", default="", help="Directory for historical verification runs")
    parser.add_argument("--webhook", default="", help="Webhook URL to alert when verification fails")
    parser.add_argument("--publish", action="store_true",
                        help="Show the result on the dashboard of the Fereld server you are logged in to")
    parser.add_argument("--no-history", action="store_true", help="Do not persist run history")
    parser.add_argument(
        "--accept-removed",
        action="store_true",
        help="Approve the current case list as the new baseline after deliberately removing cases",
    )


def _reason(exc: Exception) -> str:
    """Say what to fix without printing suite contents, which can include tokens."""
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark:
        return f"The suite is not valid YAML at line {exc.problem_mark.line + 1}, column {exc.problem_mark.column + 1}."
    if isinstance(exc, FileNotFoundError):
        return f"File not found: {exc.filename}"
    if type(exc) in (ValueError, FileExistsError):
        return str(exc)
    return "Check suite, approval, repetition count and endpoint configuration."


def run_demo() -> None:
    """Check a good and a bad release of the assistant in examples/ai-release-check."""
    import threading
    from http.server import ThreadingHTTPServer

    from .demo_assistant import Handler

    suite = Path(__file__).with_name("demo_suite.yaml")
    blocked = []
    for release, change in ((1, "the current release"), (2, "an update that looks fine in a quick manual test")):
        handler = type("Release", (Handler,), {"release": release})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            data = {**load_ai_suite(suite), "endpoint": f"http://127.0.0.1:{server.server_port}/ask"}
            names = {case["id"]: case["name"] for case in data["cases"]}
            result = verify_ai_suite(data, save_history=False)
        finally:
            server.shutdown()
            server.server_close()
        print(f"Release {release}: {change}")
        for case in result["cases"]:
            print(f"  {'PASS' if case['passed'] else 'FAIL'}  {names[case['id']]}")
        blocked.append(not result["passed"])
        print("  Blocked. In CI this exits 1.\n" if blocked[-1] else "  Safe to ship.\n")
    if blocked != [False, True]:
        sys.exit("The demo did not give the expected result. Please report it with this output.")
    print("Release 2 answers from a retired refund policy and shows a guest the salary bands.\n"
          "To check your own assistant, start from this suite:\n"
          "https://github.com/sasivardhini/fereld/blob/main/examples/ai-release-check/ai-suite.yaml")


def publish(result: dict) -> None:
    """Send case names and diagnoses to the control plane. Questions and answers are not in the result."""
    try:
        from .config import config  # Not part of the standalone fereld-verify package.
        server, key = config.control_plane_url, config.api_key
    except ImportError:
        server, key = os.environ.get("FERELD_CONTROL_PLANE_URL", "http://127.0.0.1:8080"), os.environ.get("FERELD_API_KEY")
    if not key:
        raise ValueError("Run 'fereld login' or set FERELD_API_KEY.")
    report = {**result, "regressions": len((result.get("diff") or {}).get("regressions") or [])}
    keep = ("suite", "release", "passed", "incomplete", "total", "passed_count", "repeat", "p95_latency_ms", "regressions", "cases")
    status, body = _http_transport(server.rstrip("/") + "/v1/ai-checks", "POST", {"Authorization": f"Bearer {key}"},
                                   {k: report.get(k) for k in keep})
    if status != 200 or "run_id" not in json.loads(body):
        raise ValueError(f"The server answered with HTTP {status}.")


def run_verify(args: argparse.Namespace) -> None:
    if args.demo:
        return run_demo()
    if not args.suite:
        sys.exit("Give the path of a suite file, or use --demo to see a check without one.")
    try:
        paths = [Path(x).resolve() for x in (args.suite, args.baseline, args.approve_baseline, args.out, args.metrics_out) if x]
        if len(set(paths)) != len(paths):
            raise ValueError("Output overlaps inputs")
        res = verify_ai_suite(
            args.suite, history_dir=args.history_dir or None, webhook_url=args.webhook or None,
            save_history=not args.no_history, accept_removed=args.accept_removed, repeat=args.repeat,
            baseline=args.baseline, approve_baseline=args.approve_baseline, release=args.release,
        )
    except Exception as exc:
        sys.exit(f"Verification blocked. {_reason(exc)}")
    fmt = "json" if getattr(args, "json", False) else ("html" if getattr(args, "html", False) else "markdown")
    if args.metrics_out:
        write_evidence(Path(args.metrics_out), render_ai_verification_report(res, fmt="prometheus") + "\n")
    out_txt = render_ai_verification_report(res, fmt=fmt)
    if getattr(args, "out", ""):
        write_evidence(Path(args.out), out_txt + "\n")
        print(f"Wrote AI reliability report to {args.out}")
    else:
        print(out_txt)
    if args.publish:
        try:
            publish(res)
        except Exception as exc:
            reason = str(exc) if type(exc) is ValueError else "The server cannot be reached."
            print(f"The result was not published. {reason}", file=sys.stderr)
    if not res.get("passed"):
        sys.exit(1)


class ShowVersion(argparse.Action):
    """Read the installed version only when someone asks for it."""

    def __init__(self, option_strings, dest, package):
        super().__init__(option_strings, dest, nargs=0, default=argparse.SUPPRESS, help="Show the installed version and exit")
        self.package = package

    def __call__(self, parser, *_):
        try:
            print(self.package, version(self.package))
        except PackageNotFoundError:
            print(self.package, "version unknown, it is running from source")
        parser.exit()


def main() -> None:
    parser = argparse.ArgumentParser(prog="fereld-verify", description="Check an AI assistant's answers, sources and permissions")
    parser.add_argument("--version", action=ShowVersion, package="fereld-verify")
    add_verify_arguments(parser)
    run_verify(parser.parse_args())


if __name__ == "__main__":
    main()
