"""Tests for the reproducible reliability soak harness."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.soak_reliability import run_soak  # noqa: E402


class SoakReliabilityTests(unittest.TestCase):
    def test_soak_reports_pass_and_percentiles_when_healthy(self):
        calls = []

        def _ok_probe(url: str, headers: dict) -> int:
            calls.append(url)
            return 200

        report = run_soak(
            "http://127.0.0.1:8080",
            api_key="test-key",
            duration_seconds=0.15,
            interval_seconds=0.05,
            probe_fn=_ok_probe,
        )
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(report["error_count"], 0)
        self.assertGreaterEqual(report["checks"], 2)
        self.assertGreaterEqual(report["latency"]["count"], 2)
        self.assertTrue(any(u.endswith("/health/ready") for u in calls))
        self.assertTrue(any(u.endswith("/v1/cluster/ha/status") for u in calls))

    def test_soak_fails_closed_on_unhealthy_probe(self):
        def _bad_probe(url: str, headers: dict) -> int:
            return 503

        report = run_soak(
            "http://127.0.0.1:8080",
            duration_seconds=0.05,
            interval_seconds=0.05,
            probe_fn=_bad_probe,
        )
        self.assertEqual(report["status"], "FAILED")
        self.assertGreaterEqual(report["error_count"], 1)


if __name__ == "__main__":
    unittest.main()
