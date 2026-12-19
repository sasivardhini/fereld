"""Tests for existing Docker Compose discovery, compatibility scanner, and recovery reports."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sdk.fereld.recovery_scanner import render_recovery_report, scan_compose_project  # noqa: E402


class RecoveryScannerTests(unittest.TestCase):
    def test_scan_existing_ai_compose_stack_and_detect_warnings(self):
        compose_yaml = """
services:
  db:
    image: pgvector/pgvector:pg16
    restart: unless-stopped
  qdrant:
    image: qdrant/qdrant:v1.12.0
    restart: unless-stopped
  ollama:
    image: ollama/ollama:latest
  webui:
    image: ghcr.io/open-webui/open-webui:main
    volumes:
      - ./uploads:/app/backend/data
volumes:
  pgdata: {}
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "docker-compose.yml"
            p.write_text(compose_yaml, encoding="utf-8")
            res = scan_compose_project(tmp)

        self.assertEqual(res["status"], "READY_WITH_WARNINGS")
        self.assertEqual(res["databases"], ["db", "qdrant"])
        self.assertEqual(res["ai_services"], ["ollama", "webui"])
        self.assertEqual(res["named_volumes"], ["pgdata"])
        self.assertEqual(len(res["bind_mounts"]), 1)
        self.assertTrue(any("latest" in w for w in res["warnings"]))
        self.assertTrue(any("bind mount" in w for w in res["warnings"]))
        self.assertTrue(any("pg_dump" in c for c in res["recommended_checks"]))
        self.assertTrue(any("/api/tags" in c for c in res["recommended_checks"]))

        md = render_recovery_report(res, rehearsal_result={"verification": "passed", "duration_seconds": 12.4})
        self.assertIn("Fereld Recovery Readiness & Evidence Report", md)
        self.assertIn("12.4s", md)

        js = json.loads(render_recovery_report(res, fmt="json"))
        self.assertEqual(js["databases"], ["db", "qdrant"])

    def test_scan_clean_pinned_compose_project_is_ready(self):
        clean_yaml = """
services:
  postgres:
    image: postgres:16.4-alpine
    restart: always
    volumes:
      - pgdata:/var/lib/postgresql/data
volumes:
  pgdata: {}
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "compose.yaml"
            p.write_text(clean_yaml, encoding="utf-8")
            res = scan_compose_project(p)

        self.assertEqual(res["status"], "READY")
        self.assertEqual(res["warnings"], [])


if __name__ == "__main__":
    unittest.main()
