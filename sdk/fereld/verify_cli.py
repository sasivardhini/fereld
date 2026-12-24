"""Arguments and handler for `fereld verify-ai`, also installed alone as `fereld-verify`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .ai_reliability import render_ai_verification_report, verify_ai_suite, write_evidence


def add_verify_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("suite", help="Path to AI verification suite YAML/JSON file")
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
    parser.add_argument("--no-history", action="store_true", help="Do not persist run history")
    parser.add_argument(
        "--accept-removed",
        action="store_true",
        help="Approve the current case list as the new baseline after deliberately removing cases",
    )


def run_verify(args: argparse.Namespace) -> None:
    try:
        paths = [Path(x).resolve() for x in (args.suite, args.baseline, args.approve_baseline, args.out, args.metrics_out) if x]
        if len(set(paths)) != len(paths):
            raise ValueError("Output overlaps inputs")
        res = verify_ai_suite(
            args.suite, history_dir=args.history_dir or None, webhook_url=args.webhook or None,
            save_history=not args.no_history, accept_removed=args.accept_removed, repeat=args.repeat,
            baseline=args.baseline, approve_baseline=args.approve_baseline, release=args.release,
        )
    except Exception:
        sys.exit("Verification blocked. Check suite, approval, repetition count and endpoint configuration.")
    fmt = "json" if getattr(args, "json", False) else ("html" if getattr(args, "html", False) else "markdown")
    if args.metrics_out:
        write_evidence(Path(args.metrics_out), render_ai_verification_report(res, fmt="prometheus") + "\n")
    out_txt = render_ai_verification_report(res, fmt=fmt)
    if getattr(args, "out", ""):
        write_evidence(Path(args.out), out_txt + "\n")
        print(f"Wrote AI reliability report to {args.out}")
    else:
        print(out_txt)
    if not res.get("passed"):
        sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(prog="fereld-verify", description="Check an AI assistant's answers, sources and permissions")
    add_verify_arguments(parser)
    run_verify(parser.parse_args())


if __name__ == "__main__":
    main()
