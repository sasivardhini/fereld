import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.routes import dashboard, tasks
from control_plane.state import TaskRecord, WebEndpointRecord, state


class StatusDataMinimizationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = patch.object(config, "DB_PATH", Path(directory.name) / "status.db")
        path.start()
        self.addCleanup(path.stop)
        url = patch.object(config, "DATABASE_URL", "")
        url.start()
        self.addCleanup(url.stop)
        init_db()
        self.auth = {"org_id": "summary-test", "role": "read_only"}
        self.task = TaskRecord(
            task_id="task-summary", org_id="summary-test", app_name="app", function_name="fn",
            image="python:3.10-slim", env={"API_TOKEN": "resolved-secret-value"},
            secrets=[{"env_vars": {"PASSWORD": "inline-secret-value"}}],
            payload_b64="private-function-payload", result_b64="private-result-value",
            debug_context={"frames": [{"locals": {"secret": "private-debug-value"}}]},
            invocation={"body": "private-request-value"}, logs=["private-log-value"],
            image_recipe={"args": ["private-build-value"]}, status="COMPLETED",
            worker_id="worker-summary", attempt_count=2, fencing_token=2,
        )
        self.endpoint = WebEndpointRecord(
            org_id="summary-test", app_name="app", function_name="serve", image="python:3.10-slim",
            payload_b64="private-endpoint-payload",
            secrets=[{"env_vars": {"PASSWORD": "private-endpoint-secret"}}],
        )

    async def test_summary_does_not_serialize_execution_inputs_or_outputs(self):
        jobs = [{"org_id": "summary-test", "app_name": "app", "function_name": "cron",
                 "job_key": "app.cron", "schedule_type": "PERIOD", "schedule_expr": "60",
                 "image": "python:3.10-slim", "payload_b64": "private-cron-payload",
                 "image_recipe": {"token": "private-cron-build"}}]
        with patch.object(state, "tasks", {self.task.task_id: self.task}), \
                patch.object(state, "web_endpoints", {"app.serve": self.endpoint}), \
                patch.object(Database, "load_cron_jobs", return_value=jobs):
            summary = await dashboard.get_system_status(self.auth)
        self.assertEqual(summary["total_tasks"], 1)
        self.assertEqual(summary["tasks"][0]["fencing_token"], 2)
        self.assertEqual(summary["tasks"][0]["worker_id"], "worker-summary")
        self.assertEqual(summary["endpoints"][0]["function_name"], "serve")
        self.assertEqual(summary["cron_jobs"][0]["job_key"], "app.cron")
        serialized = json.dumps({key: summary[key] for key in ("tasks", "endpoints", "cron_jobs")})
        self.assertNotIn("private-", serialized)
        self.assertNotIn("secret-value", serialized)
        for forbidden in ("env", "secrets", "payload_b64", "result_b64", "debug_context", "invocation", "image_recipe", "logs"):
            self.assertNotIn(forbidden, summary["tasks"][0])

    async def test_task_detail_preserves_result_without_execution_secrets(self):
        with patch.object(state, "tasks", {self.task.task_id: self.task}):
            detail = await tasks.get_task(self.task.task_id, self.auth)
        self.assertEqual(detail["result_b64"], "private-result-value")
        self.assertEqual(detail["status"], "COMPLETED")
        for field in ("env", "secrets", "payload_b64", "invocation", "image_recipe"):
            self.assertNotIn(field, detail)
