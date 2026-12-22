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

        self.assertEqual(res["status"], "NOT_ELIGIBLE_FOR_REHEARSAL")
        self.assertFalse(res["planner_eligible"])
        self.assertTrue(res["planner_blockers"])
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
        self.assertFalse(js["planner_eligible"])

    def test_scan_rejects_unpinned_postgres_matching_planner(self):
        unpinned_yaml = """
services:
  web:
    image: nginx:1.27
    restart: always
  postgres:
    image: postgres:17
    restart: always
    volumes:
      - pgdata:/var/lib/postgresql/data
volumes:
  pgdata: {}
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "compose.yaml"
            p.write_text(unpinned_yaml, encoding="utf-8")
            res = scan_compose_project(p)

        self.assertEqual(res["status"], "NOT_ELIGIBLE_FOR_REHEARSAL")
        self.assertFalse(res["planner_eligible"])
        self.assertIn("Use a digest-pinned official PostgreSQL image", res["planner_blockers"])

    def test_scan_clean_digest_pinned_compose_project_is_ready(self):
        clean_yaml = """
services:
  postgres:
    image: postgres:17@sha256:2c8b5bd9fc09bfde001dd6a6f7cd19294a20be098d555b64c945a1de8a233a49
    restart: always
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
    volumes:
      - pgdata:/var/lib/postgresql/data
  api:
    image: postgrest/postgrest:v12.2.12@sha256:5f4ce744539bbba786b4e24dbbd95bdb2a956dcf568c5374995a0ff4a68f5bd2
    restart: always
volumes:
  pgdata: {}
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "compose.yaml"
            p.write_text(clean_yaml, encoding="utf-8")
            res = scan_compose_project(p)

        self.assertEqual(res["status"], "READY")
        self.assertTrue(res["planner_eligible"])
        self.assertEqual(res["planner_blockers"], [])
        self.assertEqual(res["warnings"], [])


if __name__ == "__main__":
    unittest.main()
