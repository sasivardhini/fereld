"""Behavioral tests covering Categories 7, 8 (PITR), 10, 12, 14, and 16."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import sys
import tempfile
import time
import unittest
from pathlib import Path

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.ha_coordinator import HACoordinator  # noqa: E402
from control_plane.observability import export_diagnostic_bundle  # noqa: E402
from control_plane.routes.artifacts import ArtifactRegisterRequest, _validate_sha256, register_artifact  # noqa: E402
from control_plane.routes.billing import (  # noqa: E402
    BudgetRequest,
    TopupRequest,
    _verify_stripe_signature,
    export_billing_usage,
    get_org_budget,
    get_wallet,
    set_org_budget,
    topup_wallet,
)
from control_plane.routes.health import live as health_live, ready as health_ready  # noqa: E402
from control_plane.routes.metrics import get_prometheus_metrics as prometheus_metrics  # noqa: E402
from control_plane.routes.openai import LLMRegisterRequest, list_models, register_llm  # noqa: E402
from control_plane.routes.platform import CloudPlanReq, plan_cloud_provision  # noqa: E402
from control_plane.routes.state_stores import (  # noqa: E402
    delete_dict_key,
    get_dict_key,
    get_queue_size,
    queue_pop_item,
    queue_put_item,
    set_dict_key,
)
from scripts.postgres_pitr import prepare_pitr_data_dir  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class RemainingCategoriesCompleteTests(IsolatedDatabaseTestCase):
    def test_cat7_storage_artifacts_dict_and_queue_isolation(self):
        org_a = Database.create_organization("st-org-a")["org_id"]
        org_b = Database.create_organization("st-org-b")["org_id"]
        auth_a = {"org_id": org_a, "role": "member"}
        auth_b = {"org_id": org_b, "role": "member"}

        digest = hashlib.sha256(b"artifact-bytes").hexdigest()
        self.assertEqual(_validate_sha256(digest.upper()), digest)
        with self.assertRaises(HTTPException):
            _validate_sha256("not-a-sha256")

        reg = asyncio.run(
            register_artifact(
                ArtifactRegisterRequest(name="weights", version="v1", sha256=digest, size_bytes=14),
                auth=auth_a,
            )
        )
        self.assertEqual(reg["status"], "REGISTERED")

        asyncio.run(set_dict_key("cfg", "mode", {"value": "prod"}, auth=auth_a))
        self.assertEqual(asyncio.run(get_dict_key("cfg", "mode", auth=auth_a))["value"], "prod")
        with self.assertRaises(HTTPException) as ctx_b:
            asyncio.run(get_dict_key("cfg", "mode", auth=auth_b))
        self.assertEqual(ctx_b.exception.status_code, 404)
        asyncio.run(delete_dict_key("cfg", "mode", auth=auth_a))

        asyncio.run(queue_put_item("jobs", {"item": {"id": 1}}, auth=auth_a))
        self.assertEqual(asyncio.run(get_queue_size("jobs", auth=auth_a))["size"], 1)
        popped = asyncio.run(queue_pop_item("jobs", auth=auth_a))
        self.assertEqual(popped["item"]["id"], 1)

    def test_cat8_postgres_pitr_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            pgdata = Path(tmp) / "pgdata"
            wal = Path(tmp) / "wal"
            pgdata.mkdir()
            wal.mkdir()
            res = prepare_pitr_data_dir(
                str(pgdata),
                wal_archive_dir=str(wal),
                target_time_iso="2026-12-18T10:00:00+00:00",
                target_action="promote",
            )
            self.assertTrue(Path(res["signal_file"]).is_file())
            conf_text = Path(res["auto_conf"]).read_text()
            self.assertIn("recovery_target_time = '2026-12-18T10:00:00+00:00'", conf_text)
            self.assertIn("recovery_target_action = 'promote'", conf_text)

    def test_cat10_and_cat12_ai_model_registry_and_cloud_plan(self):
        org = Database.create_organization("ai-cloud-org")["org_id"]
        admin_auth = {"org_id": org, "role": "admin", "is_root_admin": True}
        ro_auth = {"org_id": org, "role": "read_only"}

        reg = asyncio.run(
            register_llm(
                LLMRegisterRequest(model_id="qwen2.5:0.5b", app_name="llm-app", function_name="chat"),
                auth=admin_auth,
            )
        )
        self.assertEqual(reg["status"], "REGISTERED")
        models = asyncio.run(list_models(auth=ro_auth))
        self.assertTrue(any(m["id"] == "qwen2.5:0.5b" for m in models["data"]))

        plan = asyncio.run(plan_cloud_provision(CloudPlanReq(provider="aws", gpu_type="A100", count=2), auth=admin_auth))
        self.assertEqual(plan["status"], "PLANNED_DRY_RUN")
        self.assertEqual(plan["skypilot_spec"]["resources"]["accelerators"], "A100:2")

    def test_cat14_and_cat16_billing_stripe_and_observability_ops(self):
        org = Database.create_organization("bill-obs-org")["org_id"]
        root_admin = {"org_id": org, "role": "admin", "is_root_admin": True}
        org_admin = {"org_id": org, "role": "admin", "is_root_admin": False}

        asyncio.run(topup_wallet(TopupRequest(org_id=org, amount_usd=25.0, description="credit"), auth=root_admin))
        w = asyncio.run(get_wallet(org_id=org, auth=org_admin))
        self.assertGreaterEqual(w["wallet"]["balance_usd"], 25.0)

        set_b = asyncio.run(set_org_budget(BudgetRequest(monthly_limit_usd=100.0, alert_threshold_pct=80.0), auth=org_admin))
        self.assertEqual(set_b["monthly_limit_cents"], 10000)
        b = asyncio.run(get_org_budget(auth=org_admin))
        self.assertTrue(b["allowed"])

        csv_resp = asyncio.run(export_billing_usage(format="csv", auth=org_admin))
        self.assertIn("text/csv", csv_resp.media_type)

        # Stripe signature verification
        raw = b'{"id":"evt_1","type":"checkout.session.completed"}'
        sec = "whsec_test_123"
        ts = str(int(time.time()))
        sig = hmac.new(sec.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
        _verify_stripe_signature(raw, f"t={ts},v1={sig}", sec)
        with self.assertRaises(HTTPException) as ctx_sig:
            _verify_stripe_signature(raw, f"t={ts},v1=deadbeef", sec)
        self.assertEqual(ctx_sig.exception.status_code, 401)

        # Category 16 Observability & Ops
        self.assertEqual(health_live()["status"], "ok")
        self.assertEqual(health_ready()["status"], "ready")
        metrics_resp = asyncio.run(prometheus_metrics())
        self.assertIn("fereld_", metrics_resp.body.decode("utf-8"))
        diag = export_diagnostic_bundle()
        self.assertIn("schema", diag)
        HACoordinator.set_draining(True, node_id="obs-node-1")
        HACoordinator.set_draining(False, node_id="obs-node-1")


if __name__ == "__main__":
    unittest.main()
