import json
import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.observability import export_otlp_span, send_alertmanager_alert


from tests._isolated_db import IsolatedDatabaseTestCase


class ObservabilityTests(IsolatedDatabaseTestCase):
    def test_alertmanager_and_otlp_collector_delivery(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: list[tuple[str, object]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        prev_no_proxy = os.environ.get("no_proxy")
        prev_NO_PROXY = os.environ.get("NO_PROXY")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            a_res = send_alertmanager_alert(
                f"{base}/api/v2/alerts",
                "HighQueueDepth",
                "warning",
                "Queue exceeded threshold",
                labels={"api_key": "secret-should-redact", "org_id": "org-obs"},
            )
            self.assertTrue(a_res["delivered"])

            o_res = export_otlp_span(
                f"{base}/v1/traces",
                "0123456789abcdef0123456789abcdef",
                "scheduler.claim",
                attributes={"token": "secret-token", "task_id": "t-1"},
            )
            self.assertTrue(o_res["exported"])
        finally:
            if prev_no_proxy is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_no_proxy
            if prev_NO_PROXY is None:
                os.environ.pop("NO_PROXY", None)
            else:
                os.environ["NO_PROXY"] = prev_NO_PROXY
            srv.shutdown()
            srv.server_close()

        self.assertEqual(len(received), 2)
        self.assertEqual(received[0][0], "/api/v2/alerts")
        self.assertEqual(received[0][1][0]["labels"]["api_key"], "[REDACTED]")
        self.assertEqual(received[1][0], "/v1/traces")
        span_attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in received[1][1]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
        }
        self.assertEqual(span_attrs["token"], "[REDACTED]")
        self.assertEqual(span_attrs["task_id"], "t-1")

    def test_live_observability_prometheus_metrics_and_jaeger_otlp(self):
        import asyncio
        import json
        import shutil
        import subprocess
        import urllib.request
        import uuid
        from control_plane.observability import export_otlp_span
        from control_plane.routes.metrics import get_prometheus_metrics

        # 1. Verify Prometheus exposition format from /metrics route
        resp = asyncio.run(get_prometheus_metrics())
        body = resp.body.decode("utf-8")
        self.assertIn("# TYPE ", body)

        # 2. Verify live OTLP trace ingestion into Jaeger v2 (jaegertracing/jaeger:2.23.0)
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            self.skipTest("Docker unavailable")
        if subprocess.run(["docker", "image", "inspect", "jaegertracing/jaeger:2.23.0"], capture_output=True).returncode != 0:
            self.skipTest("jaegertracing/jaeger:2.23.0 image not cached locally")

        jname = f"fereld-jaeger-e2e-{uuid.uuid4().hex[:8]}"
        prev_np = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    jname,
                    "-p",
                    "127.0.0.1::4318",
                    "-p",
                    "127.0.0.1::16686",
                    "jaegertracing/jaeger:2.23.0",
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            p_otlp = int(
                subprocess.run(["docker", "port", jname, "4318/tcp"], check=True, capture_output=True, text=True)
                .stdout.strip()
                .splitlines()[0]
                .rsplit(":", 1)[1]
            )
            p_query = int(
                subprocess.run(["docker", "port", jname, "16686/tcp"], check=True, capture_output=True, text=True)
                .stdout.strip()
                .splitlines()[0]
                .rsplit(":", 1)[1]
            )

            trace_id = uuid.uuid4().hex
            for _ in range(25):
                try:
                    res = export_otlp_span(
                        f"http://127.0.0.1:{p_otlp}/v1/traces",
                        trace_id=trace_id,
                        span_name="fereld.e2e.dispatch",
                        attributes={"org_id": "org-obs", "api_key": "om-secret-should-redact"},
                    )
                    if res.get("exported"):
                        break
                except Exception:
                    time.sleep(0.25)
            else:
                self.fail("Jaeger OTLP collector never accepted span")

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(15):
                try:
                    with opener.open(f"http://127.0.0.1:{p_query}/api/traces/{trace_id}", timeout=3) as r:
                        if r.status == 200:
                            data = json.loads(r.read().decode("utf-8"))
                            spans = (data.get("data") or [{}])[0].get("spans", [])
                            if spans and spans[0].get("operationName") == "fereld.e2e.dispatch":
                                attrs = {t["key"]: t["value"] for t in spans[0].get("tags", [])}
                                self.assertNotEqual(attrs.get("api_key"), "om-secret-should-redact")
                                return
                except Exception:
                    time.sleep(0.25)
            self.fail(f"Trace {trace_id} not visible in Jaeger Query API")
        finally:
            if prev_np is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_np
            subprocess.run(["docker", "rm", "-f", jname], capture_output=True)


if __name__ == "__main__":
    unittest.main()
