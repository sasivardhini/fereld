import argparse
import collections
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import uuid

from fereld import handover, releases

Usage = collections.namedtuple("Usage", "total used free")
GiB = 1024 ** 3


class FakeDocker:
    """Stand-in for handover._run: first matching token set wins."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, args, timeout=60):
        self.calls.append(list(args))
        for tokens, result in self.responses:
            if all(t in args for t in tokens):
                rc, out, err = result
                return subprocess.CompletedProcess(args, rc, out, err)
        return subprocess.CompletedProcess(args, 1, "", "unexpected command: " + " ".join(args))


def config_json(services, volumes=None):
    return json.dumps({"name": "demo", "services": services, "volumes": volumes or {}})


def ps_line(service, state="running", health="", image="python:3.12-slim", exit_code=0, publishers=None):
    return json.dumps({"Service": service, "Name": f"demo-{service}-1", "State": state, "Health": health, "Image": image,
                       "ExitCode": exit_code, "Status": "Up", "Publishers": publishers or []})


def healthy_responses(config, ps="", extra=()):
    return list(extra) + [
        (("{{.ServerVersion}}",), (0, "27.3.1\n", "")),
        (("{{.DockerRootDir}}",), (0, "/var/lib/docker\n", "")),
        (("{{json .Runtimes}}",), (0, '{"runc":{}}', "")),
        (("compose", "version", "--short"), (0, "2.29.7\n", "")),
        (("config", "--quiet"), (0, "", "")),
        (("config", "json"), (0, config, "")),
        (("ps", "json"), (0, ps, "")),
        (("systemctl", "is-enabled", "docker"), (0, "enabled\n", "")),
        (("image", "inspect"), (0, "[]", "")),
    ]


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manifest = self.root / "compose.yaml"
        self.manifest.write_text("services: {}\n")

    def preflight(self, fake, system="Linux", which=None, free=100, **kw):
        which = which or {}
        with patch.object(handover, "_run", fake), \
                patch.object(handover.shutil, "which", side_effect=lambda name: which.get(name)), \
                patch.object(handover.shutil, "disk_usage", return_value=Usage(500 * GiB, 0, free * GiB)), \
                patch.object(handover.os.path, "isdir", return_value=True):
            return handover.preflight("demo", str(self.manifest), system=system, **kw)

    @staticmethod
    def by_name(report, name):
        return [c for c in report["checks"] if c["name"] == name]


class ParsingTests(Base):
    def test_json_records_accepts_array_ndjson_and_empty(self):
        self.assertEqual(handover.parse_json_records('[{"a": 1}, {"a": 2}]'), [{"a": 1}, {"a": 2}])
        self.assertEqual(handover.parse_json_records('{"a": 1}\n{"a": 2}\n'), [{"a": 1}, {"a": 2}])
        self.assertEqual(handover.parse_json_records("  \n"), [])

    def test_compose_major_version(self):
        self.assertEqual(handover.compose_major_version("2.29.7"), 2)
        self.assertEqual(handover.compose_major_version("v5.1.3"), 5)
        self.assertEqual(handover.compose_major_version("1.29.2, build 5becea4c"), 1)
        self.assertIsNone(handover.compose_major_version("garbage"))

    def test_gpu_request_detection(self):
        gpu = {"services": {"llm": {"deploy": {"resources": {"reservations": {"devices": [
            {"driver": "nvidia", "count": 1, "capabilities": ["gpu"]}]}}}}}}
        self.assertTrue(handover.gpu_requested(gpu))
        self.assertTrue(handover.gpu_requested({"services": {"x": {"deploy": {"resources": {"reservations": {"devices": [
            {"capabilities": [["gpu"]]}]}}}}}}))
        self.assertFalse(handover.gpu_requested({"services": {"web": {"image": "nginx"}}}))

    def test_postgres_image_detection(self):
        for image in ("postgres:17-alpine", "public.ecr.aws/supabase/postgres:17.1", "pgvector/pgvector:pg16",
                      "postgis/postgis:16-3.4", "docker.io/library/postgres@sha256:abc"):
            self.assertTrue(handover.looks_like_postgres(image), image)
        for image in ("nginx:alpine", "redis:7", None, "mysql:8"):
            self.assertFalse(handover.looks_like_postgres(image), image)

    def test_runtime_detection(self):
        self.assertTrue(handover.runtimes_include_nvidia('{"nvidia": {"path": "nvidia-container-runtime"}, "runc": {}}'))
        self.assertFalse(handover.runtimes_include_nvidia('{"runc": {}}'))

    def test_sql_ascii_fails_and_utf8_passes(self):
        def result(rc, out, err=""):
            return subprocess.CompletedProcess([], rc, out, err)
        self.assertEqual(handover.encoding_check("db", result(0, "SQL_ASCII\n"))["status"], "FAIL")
        self.assertEqual(handover.encoding_check("db", result(0, "sql_ascii"))["status"], "FAIL")
        self.assertEqual(handover.encoding_check("db", result(0, "UTF8\n"))["status"], "PASS")
        self.assertEqual(handover.encoding_check("db", result(2, "", "role does not exist"))["status"], "WARN")

    def test_loopback_warning(self):
        linux = handover.loopback_check("http://127.0.0.1:11434", "Linux")
        self.assertEqual(linux["status"], "WARN")
        self.assertIn("host.docker.internal", linux["detail"])
        self.assertIn("host-gateway", linux["detail"])
        self.assertEqual(handover.loopback_check("http://localhost:8000/v1", "Linux")["status"], "WARN")
        self.assertIn("host.docker.internal", handover.loopback_check("http://127.0.0.1:1", "Darwin")["detail"])
        self.assertIsNone(handover.loopback_check("http://host.docker.internal:11434", "Linux"))
        self.assertIsNone(handover.loopback_check("http://10.0.0.5:11434", "Linux"))

    def test_service_states(self):
        rows = [json.loads(ps_line("web", health="healthy")), json.loads(ps_line("db", health="unhealthy")),
                json.loads(ps_line("migrate", state="exited", exit_code=0)), json.loads(ps_line("worker", state="exited", exit_code=1))]
        checks = {c["name"]: c["status"] for c in handover.service_state_checks(rows, ["web", "db", "migrate", "worker", "cache"])}
        self.assertEqual(checks, {"service web": "PASS", "service db": "FAIL", "service migrate": "WARN",
                                  "service worker": "FAIL", "service cache": "FAIL"})

    def test_image_digests_and_previous_release(self):
        rows = [json.loads(ps_line("web", image="nginx:alpine")), json.loads(ps_line("db", image="postgres"))]
        inspect = [{"Id": "sha256:aaa", "RepoTags": ["nginx:alpine"], "RepoDigests": ["nginx@sha256:111"]},
                   {"Id": "sha256:bbb", "RepoTags": ["postgres:latest"], "RepoDigests": []}]
        digests = handover.image_digests(rows, inspect)
        self.assertEqual(digests["web"], {"image": "nginx:alpine", "image_id": "sha256:aaa", "repo_digests": ["nginx@sha256:111"]})
        self.assertEqual(digests["db"]["image_id"], "sha256:bbb")
        history = {"current": {"id": "c"}, "operations": [
            {"status": "succeeded", "release": {"id": "a"}}, {"status": "failed", "release": {"id": "b"}},
            {"status": "succeeded", "release": {"id": "c"}}]}
        self.assertEqual(handover.previous_release(history)["id"], "a")
        self.assertIsNone(handover.previous_release({"current": {"id": "c"}, "operations": []}))

    def test_invalid_project_rejected(self):
        for name in ("Demo", "-x", "a b", "", "x" * 64):
            with self.assertRaises(ValueError):
                handover.base_command(name, str(self.manifest))


class ModelEndpointTests(unittest.TestCase):
    def fetcher(self, routes):
        def fetch(url, timeout):
            for suffix, payload in routes.items():
                if url.endswith(suffix):
                    if isinstance(payload, Exception):
                        raise payload
                    return payload
            raise urllib.error.URLError("connection refused")
        return fetch

    def test_ollama_model_listed_with_implicit_latest_tag(self):
        fetch = self.fetcher({"/api/tags": {"models": [{"name": "llama3.2:latest", "model": "llama3.2:latest"}]}})
        checks = handover.model_endpoint_checks("http://ollama:11434", "llama3.2", "Linux", fetch=fetch)
        self.assertEqual([c["status"] for c in checks], ["PASS", "PASS"])

    def test_missing_model_fails(self):
        fetch = self.fetcher({"/api/tags": {"models": [{"name": "qwen2:7b"}]}})
        checks = handover.model_endpoint_checks("http://ollama:11434", "llama3.2", "Linux", fetch=fetch)
        self.assertEqual(checks[-1]["status"], "FAIL")
        self.assertIn("qwen2:7b", checks[-1]["detail"])

    def test_openai_compatible_fallback(self):
        fetch = self.fetcher({"/api/tags": urllib.error.URLError("404"), "/v1/models": {"object": "list", "data": [{"id": "gpt-oss-20b"}]}})
        checks = handover.model_endpoint_checks("http://vllm:8000/", "gpt-oss-20b", "Linux", fetch=fetch)
        self.assertEqual([c["status"] for c in checks], ["PASS", "PASS"])
        self.assertIn("OpenAI-compatible", checks[0]["detail"])

    def test_unreachable_fails_and_loopback_warns(self):
        checks = handover.model_endpoint_checks("http://127.0.0.1:9", None, "Linux", fetch=self.fetcher({}))
        self.assertEqual([c["status"] for c in checks], ["WARN", "FAIL"])

    def test_non_model_json_is_not_accepted(self):
        fetch = self.fetcher({"/api/tags": {"status": "ok"}, "/v1/models": {"hello": "world"}})
        self.assertEqual(handover.model_endpoint_checks("http://x:1", None, "Linux", fetch=fetch)[-1]["status"], "FAIL")


class PreflightTests(Base):
    def test_all_pass(self):
        config = config_json({"web": {"image": "nginx:alpine", "restart": "unless-stopped"}})
        report = self.preflight(FakeDocker(healthy_responses(config)))
        self.assertTrue(report["passed"], report)
        self.assertFalse([c for c in report["checks"] if c["status"] != "PASS"], report)
        names = {c["name"] for c in report["checks"]}
        self.assertTrue({"docker daemon", "docker compose", "compose file", "free disk", "os/arch", "restart policy",
                         "docker starts on boot"} <= names)

    def test_daemon_unreachable_fails_fast(self):
        fake = FakeDocker([(("{{.ServerVersion}}",), (1, "", "Cannot connect to the Docker daemon"))])
        report = self.preflight(fake)
        self.assertFalse(report["passed"])
        self.assertEqual(self.by_name(report, "docker daemon")[0]["status"], "FAIL")

    def test_compose_v1_and_invalid_file_fail(self):
        fake = FakeDocker([(("compose", "version", "--short"), (0, "1.29.2\n", "")),
                           (("config", "--quiet"), (15, "", "services.web.image must be a string"))]
                          + healthy_responses(config_json({})))
        report = self.preflight(fake)
        self.assertEqual(self.by_name(report, "docker compose")[0]["status"], "FAIL")
        self.assertIn("must be a string", self.by_name(report, "compose file")[0]["detail"])
        self.assertFalse(report["passed"])

    def test_low_disk_fails(self):
        report = self.preflight(FakeDocker(healthy_responses(config_json({"web": {"image": "x", "restart": "always"}}))),
                                free=5, min_free_gb=20)
        check = self.by_name(report, "free disk")[0]
        self.assertEqual(check["status"], "FAIL")
        self.assertIn("5.0 GiB", check["detail"])

    def test_restart_and_systemd_warnings(self):
        fake = FakeDocker([(("systemctl",), (1, "disabled\n", ""))] + healthy_responses(config_json({"web": {"image": "x"}})))
        report = self.preflight(fake)
        self.assertEqual(self.by_name(report, "restart policy")[0]["status"], "WARN")
        self.assertIn("web", self.by_name(report, "restart policy")[0]["detail"])
        self.assertEqual(self.by_name(report, "docker starts on boot")[0]["status"], "WARN")
        self.assertTrue(report["passed"])  # warnings do not fail preflight

    def test_systemctl_not_checked_on_macos(self):
        fake = FakeDocker(healthy_responses(config_json({"web": {"image": "x", "restart": "always"}})))
        report = self.preflight(fake, system="Darwin")
        self.assertFalse(self.by_name(report, "docker starts on boot"))
        self.assertFalse([c for c in fake.calls if c[0] == "systemctl"])

    def test_gpu_requested_without_toolkit_fails_on_linux(self):
        config = config_json({"llm": {"image": "vllm/vllm-openai", "restart": "always", "deploy": {"resources": {"reservations": {
            "devices": [{"driver": "nvidia", "count": "all", "capabilities": ["gpu"]}]}}}}})
        self.assertEqual(self.by_name(self.preflight(FakeDocker(healthy_responses(config))), "nvidia container toolkit")[0]["status"], "FAIL")
        with_runtime = FakeDocker([(("{{json .Runtimes}}",), (0, '{"nvidia":{},"runc":{}}', ""))] + healthy_responses(config))
        self.assertEqual(self.by_name(self.preflight(with_runtime), "nvidia container toolkit")[0]["status"], "PASS")
        with_ctk = self.preflight(FakeDocker(healthy_responses(config)), which={"nvidia-ctk": "/usr/bin/nvidia-ctk"})
        self.assertEqual(self.by_name(with_ctk, "nvidia container toolkit")[0]["status"], "PASS")
        mac = self.preflight(FakeDocker(healthy_responses(config)), system="Darwin")
        self.assertEqual(self.by_name(mac, "nvidia container toolkit")[0]["status"], "FAIL")

    def test_nvidia_smi_without_toolkit_warns(self):
        config = config_json({"web": {"image": "x", "restart": "always"}})
        report = self.preflight(FakeDocker(healthy_responses(config)), which={"nvidia-smi": "/usr/bin/nvidia-smi"})
        self.assertEqual(self.by_name(report, "nvidia container toolkit")[0]["status"], "WARN")
        self.assertFalse(self.by_name(self.preflight(FakeDocker(healthy_responses(config))), "nvidia container toolkit"))

    def test_sql_ascii_database_fails_preflight(self):
        config = config_json({"db": {"image": "postgres:16", "restart": "always"}, "web": {"image": "x", "restart": "always"}})
        fake = FakeDocker([(("exec", "-T", "db"), (0, "SQL_ASCII\n", ""))] + healthy_responses(config, ps=ps_line("db") + "\n" + ps_line("web")))
        report = self.preflight(fake)
        check = self.by_name(report, "postgres encoding (db)")[0]
        self.assertEqual(check["status"], "FAIL")
        self.assertIn("UTF8", check["detail"])
        self.assertFalse(report["passed"])
        exec_call = next(c for c in fake.calls if "exec" in c)
        self.assertEqual(exec_call[exec_call.index("exec"):exec_call.index("exec") + 5], ["exec", "-T", "db", "sh", "-c"])
        self.assertIn('psql -U "${POSTGRES_USER:-postgres}"', exec_call[-1])
        self.assertIn("SHOW server_encoding", exec_call[-1])

    def test_utf8_passes_and_stopped_postgres_warns(self):
        config = config_json({"db": {"image": "postgres:16", "restart": "always"}})
        ok = self.preflight(FakeDocker([(("exec",), (0, "UTF8\n", ""))] + healthy_responses(config, ps=ps_line("db"))))
        self.assertEqual(self.by_name(ok, "postgres encoding (db)")[0]["status"], "PASS")
        stopped = FakeDocker(healthy_responses(config, ps=""))
        self.assertEqual(self.by_name(self.preflight(stopped), "postgres encoding (db)")[0]["status"], "WARN")
        self.assertFalse([c for c in stopped.calls if "exec" in c])

    def test_model_url_loopback_warning_in_preflight(self):
        config = config_json({"web": {"image": "x", "restart": "always"}})
        fetch = {"/api/tags": {"models": [{"name": "llama3.2:latest"}]}}
        with patch.object(handover, "_fetch_json", side_effect=lambda url, timeout: next(v for k, v in fetch.items() if url.endswith(k))):
            report = self.preflight(FakeDocker(healthy_responses(config)), model_url="http://127.0.0.1:11434", model="llama3.2")
        self.assertEqual(self.by_name(report, "model url reachable from containers")[0]["status"], "WARN")
        self.assertEqual(self.by_name(report, "model available")[0]["status"], "PASS")
        self.assertTrue(report["passed"])

    def test_cli_json_output_and_exit_code(self):
        parser = argparse.ArgumentParser()
        handover.add_handover_actions(parser.add_subparsers(dest="host_action"))
        args = parser.parse_args(["preflight", "--project", "demo", "--file", str(self.manifest), "--json", "--min-free-gb", "1"])
        fake = FakeDocker([(("{{.ServerVersion}}",), (1, "", "daemon down"))])
        out = io.StringIO()
        with patch.object(handover, "_run", fake), contextlib.redirect_stdout(out), \
                patch.object(handover.shutil, "disk_usage", return_value=Usage(1, 0, 50 * GiB)):
            self.assertEqual(handover.run_handover(args), 1)
        data = json.loads(out.getvalue())
        self.assertFalse(data["passed"])
        self.assertEqual(data["checks"][0]["status"], "FAIL")
        self.assertEqual(handover.HANDOVER_ACTIONS, ("preflight", "verify", "runbook"))
        self.assertEqual(set(parser._subparsers._group_actions[0].choices), set(handover.HANDOVER_ACTIONS))


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        code = 200 if self.path == "/" else 500
        body = b"order 42 saved; model said hello" if code == 200 else b"db down"
        self.send_response(code)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(201)
        self.end_headers()
        self.wfile.write(json.dumps({"echo": data, "ctype": self.headers["Content-Type"]}).encode())

    def log_message(self, *args):
        pass


class LocalServer:
    def __enter__(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class VerifyTests(Base):
    def test_http_check_status_and_text(self):
        with LocalServer() as url:
            ok = handover.http_check(url + "/", expect_text="hello", timeout=5)
            self.assertEqual([c["status"] for c in ok], ["PASS", "PASS"])
            missing = handover.http_check(url + "/", expect_text="goodbye", timeout=5)
            self.assertEqual(missing[1]["status"], "FAIL")
            error = handover.http_check(url + "/broken", timeout=5)
            self.assertEqual(error[0]["status"], "FAIL")
            self.assertIn("500", error[0]["detail"])
            post = handover.http_check(url + "/", "POST", '{"q": "hi"}', 201, '"application/json"', timeout=5)
            self.assertEqual([c["status"] for c in post], ["PASS", "PASS"])
        refused = handover.http_check("http://127.0.0.1:9/", timeout=2)
        self.assertEqual(refused[0]["status"], "FAIL")
        with self.assertRaises(ValueError):
            handover.http_check("http://127.0.0.1:9/", "POST", "{not json")

    def test_verify_records_release_digests_and_result(self):
        state = self.root / "state"
        state.mkdir()
        (state / "history.json").write_text(json.dumps({"current": {"id": "r2", "commit": "c" * 40, "manifest": "compose.yaml"},
                                                        "operations": []}))
        config = config_json({"web": {"image": "nginx:alpine"}, "db": {"image": "postgres:16"}})
        ps = ps_line("web", image="nginx:alpine") + "\n" + ps_line("db", health="healthy", image="postgres:16")
        inspect = json.dumps([{"Id": "sha256:web", "RepoTags": ["nginx:alpine"], "RepoDigests": ["nginx@sha256:1"]},
                              {"Id": "sha256:db", "RepoTags": ["postgres:16"], "RepoDigests": ["postgres@sha256:2"]}])
        fake = FakeDocker([(("image", "inspect"), (0, inspect, ""))] + healthy_responses(config, ps=ps))
        with LocalServer() as url, patch.object(handover, "_run", fake):
            record = handover.verify("demo", str(self.manifest), url + "/", expect_text="saved", directory=state)
            self.assertTrue(record["passed"], record["checks"])
            saved = json.loads(Path(record["record_path"]).read_text())
            self.assertEqual(saved["release"]["commit"], "c" * 40)
            self.assertEqual(saved["images"]["db"]["repo_digests"], ["postgres@sha256:2"])
            self.assertEqual(Path(record["record_path"]).parent, state / "verifications")
            failing = handover.verify("demo", str(self.manifest), url + "/broken", directory=state)
        self.assertFalse(failing["passed"])
        self.assertEqual(len(list((state / "verifications").glob("*.json"))), 2)

    def test_verify_fails_when_a_service_is_down(self):
        state = self.root / "state"
        config = config_json({"web": {"image": "x"}, "db": {"image": "postgres"}})
        fake = FakeDocker(healthy_responses(config, ps=ps_line("web")))
        with LocalServer() as url, patch.object(handover, "_run", fake):
            record = handover.verify("demo", str(self.manifest), url + "/", directory=state)
        self.assertFalse(record["passed"])
        self.assertIn({"name": "service db", "status": "FAIL", "detail": "no container found; is the project deployed?"}, record["checks"])
        self.assertIsNone(record["release"])


class RunbookTests(Base):
    def setUp(self):
        super().setUp()
        self.state_root = self.root / "state-root"
        env = patch.dict(os.environ, {"FERELD_HOST_STATE_DIR": str(self.state_root)})
        env.start()
        self.addCleanup(env.stop)
        outputs = {("docker", "context", "show"): "default"}
        context = patch.object(releases, "_output", side_effect=lambda args: outputs.get(tuple(args), "unix:///var/run/docker.sock"))
        context.start()
        self.addCleanup(context.stop)
        self.directory = releases._project_dir("demo")

    def seed_state(self):
        d = self.directory
        now = time.time()
        (d / "history.json").write_text(json.dumps({"current": {"id": "b" * 32, "commit": "2" * 40, "manifest": "deploy/compose.yaml"},
                                                    "operations": [
            {"kind": "git-deploy", "status": "succeeded", "timestamp": now - 7200, "release": {"id": "a" * 32, "commit": "1" * 40, "manifest": "deploy/compose.yaml"}},
            {"kind": "git-deploy", "status": "failed", "timestamp": now - 3700, "release": {"id": "f" * 32, "commit": "9" * 40, "manifest": "deploy/compose.yaml"}},
            {"kind": "git-deploy", "status": "succeeded", "timestamp": now - 3600, "release": {"id": "b" * 32, "commit": "2" * 40, "manifest": "deploy/compose.yaml"}}]}))
        for i, age in enumerate((86400, 600)):
            bid = f"bk{i}"
            (d / "backups" / bid).mkdir(parents=True)
            (d / "backups" / bid / "meta.json").write_text(json.dumps({
                "id": bid, "project": "demo", "service": "db", "engine": "postgres", "created_at": now - age,
                "file": str(d / "backups" / bid / "dump.sql.gz"), "sha256": "ab" * 32, "size_bytes": 2048 * (i + 1), "reason": "manual"}))
        (d / "drills").mkdir()
        (d / "drills" / "drill1.json").write_text(json.dumps({
            "id": "drill1", "project": "demo", "service": "db", "backup_id": "bk1", "started_at": now - 300, "finished_at": now - 280,
            "backup_seconds": 3.2, "restore_seconds": 11.5, "total_seconds": 19.9, "passed": True,
            "checks": [{"name": "row counts match", "passed": True, "detail": "orders=42"}],
            "signature": {"alg": "HMAC-SHA256", "key_id": "k1", "value": "00"}}))
        (d / "verifications").mkdir()
        (d / "verifications" / "v1.json").write_text(json.dumps({
            "id": "v1", "timestamp": now - 100, "method": "POST", "url": "http://127.0.0.1:8080/api/ask", "passed": True,
            "release": {"commit": "2" * 40}, "checks": [{"status": "PASS", "name": "app request", "detail": "POST -> 200"}]}))

    def fake_docker(self):
        config = config_json({"web": {"image": "app:1", "restart": "unless-stopped"}, "db": {"image": "postgres:16"}},
                             volumes={"pgdata": {"name": "demo_pgdata"}})
        ps = ps_line("web", image="app:1", publishers=[{"URL": "127.0.0.1", "TargetPort": 8000, "PublishedPort": 8080, "Protocol": "tcp"}]) \
            + "\n" + ps_line("db", image="postgres:16", health="healthy")
        inspect = json.dumps([{"Id": "sha256:app", "RepoTags": ["app:1"], "RepoDigests": []},
                              {"Id": "sha256:pg", "RepoTags": ["postgres:16"], "RepoDigests": ["postgres@sha256:feed"]}])
        return FakeDocker([(("volume", "inspect", "demo_pgdata"), (0, json.dumps([{"Mountpoint": "/var/lib/docker/volumes/demo_pgdata/_data"}]), "")),
                           (("image", "inspect"), (0, inspect, ""))] + healthy_responses(config, ps=ps))

    def run_cli(self, *extra):
        parser = argparse.ArgumentParser()
        handover.add_handover_actions(parser.add_subparsers(dest="host_action"))
        out = io.StringIO()
        with patch.object(handover, "_run", self.fake_docker()), contextlib.redirect_stdout(out):
            code = handover.run_handover(parser.parse_args(["runbook", "--project", "demo", "--file", str(self.manifest), *extra]))
        return code, out.getvalue().strip()

    def test_runbook_from_state_directory(self):
        self.assertTrue(str(self.directory).startswith(str(self.state_root.resolve())))
        self.seed_state()
        code, printed = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(Path(printed), self.directory / "RUNBOOK.md")
        text = Path(printed).read_text()
        for expected in (
            "# Handover runbook: demo", "| web | app:1 | sha256:app | 127.0.0.1:8080->8000/tcp | unless-stopped",
            "postgres@sha256:feed", "none (deploy adds unless-stopped)", "/var/lib/docker/volumes/demo_pgdata/_data",
            "Current release: `" + "b" * 32, f"fereld host rollback --project demo --release {'a' * 32} --yes",
            "| bk1 |", "| bk0 |", "Latest backup is 0.2 hours old", "PASSED", "restore 11.5s, total 19.9s", "row counts match",
            "HMAC-SHA256", "POST http://127.0.0.1:8080/api/ask", f"fereld host drill --project demo --file {self.manifest.resolve()}",
            f"fereld host db-restore --project demo --file {self.manifest.resolve()} --backup bk1 --yes",
            f"fereld host db-backup --project demo --file {self.manifest.resolve()}", "fereld host logs", "fereld host status",
            "fereld host git-deploy", "## Who owns what", "| Database and backups |  |  |", "## Known limits",
            "does **not** revert database", "Copy them off-host", str(self.directory / "backups"),
        ):
            self.assertIn(expected, text)
        self.assertLess(text.index("| bk1 |"), text.index("| bk0 |"))

    def test_runbook_without_history_is_honest_and_custom_output(self):
        output = self.root / "out" / "HANDOVER.md"
        code, printed = self.run_cli("--output", str(output))
        self.assertEqual((code, Path(printed)), (0, output.resolve()))
        text = output.read_text()
        self.assertIn("No backups recorded", text)
        self.assertIn("No restore drill recorded", text)
        self.assertIn("No verification recorded", text)
        self.assertIn("No previous successful release recorded", text)
        self.assertIn("--backup BACKUP_ID --yes", text)

    def test_paths_with_spaces_are_quoted(self):
        manifest = self.root / "my app" / "compose.yaml"
        manifest.parent.mkdir()
        manifest.write_text("services: {}\n")
        with patch.object(handover, "_run", self.fake_docker()):
            text = handover.render_runbook(handover.gather_runbook_state("demo", str(manifest)))
        self.assertIn(f"--file '{manifest.resolve()}'", text)


@unittest.skipUnless(os.environ.get("FERELD_LIVE_DOCKER") == "1", "set FERELD_LIVE_DOCKER=1 to run against local Docker")
class LiveHandoverTests(unittest.TestCase):
    COMPOSE = """
services:
  web:
    image: python:3.12-slim
    command: ["python", "-m", "http.server", "8000"]
    ports: ["127.0.0.1::8000"]
    restart: unless-stopped
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000', timeout=2)"]
      interval: 1s
      timeout: 3s
      retries: 30
  db:
    image: postgres:17-alpine
    restart: unless-stopped
    environment:
      POSTGRES_USER: app
      POSTGRES_PASSWORD: handover-test
      POSTGRES_DB: appdb
    volumes: [pgdata:/var/lib/postgresql/data]
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U app -d appdb"]
      interval: 1s
      timeout: 3s
      retries: 60
  legacy:
    image: postgres:17-alpine
    environment:
      POSTGRES_PASSWORD: handover-test
      POSTGRES_INITDB_ARGS: "--encoding=SQL_ASCII --locale=C"
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -U postgres"]
      interval: 1s
      timeout: 3s
      retries: 60
volumes:
  pgdata: {}
"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.manifest = cls.root / "compose.yaml"
        cls.manifest.write_text(cls.COMPOSE)
        cls.project = "fereld-handover-live-" + uuid.uuid4().hex[:8]
        cls.env = patch.dict(os.environ, {"FERELD_HOST_STATE_DIR": str(cls.root / "state")})
        cls.env.start()
        cls.base = handover.base_command(cls.project, str(cls.manifest))
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.addClassCleanup(cls.env.stop)
        cls.addClassCleanup(subprocess.run, cls.base + ["down", "-v", "--remove-orphans"], capture_output=True)
        subprocess.run(cls.base + ["up", "--detach", "--wait", "--wait-timeout", "180"], check=True, capture_output=True)
        port = subprocess.check_output(cls.base + ["port", "web", "8000"], text=True).strip().rsplit(":", 1)[1]
        cls.url = f"http://127.0.0.1:{port}/"
        cls.model_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), cls._model_handler())
        threading.Thread(target=cls.model_server.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.model_server.server_close)
        cls.addClassCleanup(cls.model_server.shutdown)
        cls.model_url = f"http://127.0.0.1:{cls.model_server.server_port}"

    @staticmethod
    def _model_handler():
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                found = self.path == "/api/tags"
                self.send_response(200 if found else 404)
                self.end_headers()
                if found:
                    self.wfile.write(json.dumps({"models": [{"name": "tinyllama:latest"}]}).encode())

            def log_message(self, *args):
                pass
        return Handler

    def cli(self, *argv):
        parser = argparse.ArgumentParser()
        handover.add_handover_actions(parser.add_subparsers(dest="host_action"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = handover.run_handover(parser.parse_args([argv[0], "--project", self.project, "--file", str(self.manifest), *argv[1:]]))
        return code, out.getvalue()

    def test_1_preflight_detects_utf8_and_sql_ascii_databases(self):
        code, out = self.cli("preflight", "--json", "--min-free-gb", "0.1", "--model-url", self.model_url, "--model", "tinyllama")
        report = json.loads(out)
        checks = {c["name"]: c for c in report["checks"]}
        self.assertEqual(checks["docker daemon"]["status"], "PASS")
        self.assertEqual(checks["docker compose"]["status"], "PASS")
        self.assertEqual(checks["compose file"]["status"], "PASS")
        self.assertEqual(checks["free disk"]["status"], "PASS")
        self.assertEqual(checks["postgres encoding (db)"]["status"], "PASS", checks["postgres encoding (db)"])
        self.assertIn("UTF8", checks["postgres encoding (db)"]["detail"])
        self.assertEqual(checks["postgres encoding (legacy)"]["status"], "FAIL", checks["postgres encoding (legacy)"])
        self.assertEqual(checks["restart policy"]["status"], "WARN")
        self.assertEqual(checks["model available"]["status"], "PASS")
        self.assertEqual(checks["model url reachable from containers"]["status"], "WARN")
        self.assertEqual(code, 1)

    def test_2_verify_passes_and_records(self):
        code, out = self.cli("verify", "--url", self.url, "--expect-text", "Directory listing", "--json",
                             "--model-url", self.model_url, "--model", "tinyllama")
        record = json.loads(out)
        self.assertEqual(code, 0, record["checks"])
        self.assertTrue(Path(record["record_path"]).is_file())
        self.assertTrue(record["images"]["web"]["image_id"].startswith("sha256:"))
        self.assertTrue({c["name"] for c in record["checks"] if c["status"] == "PASS"} >= {"service web", "service db", "service legacy"})

    def test_3_verify_fails_on_wrong_text_or_missing_model(self):
        self.assertEqual(self.cli("verify", "--url", self.url, "--expect-text", "definitely-not-here")[0], 1)
        self.assertEqual(self.cli("verify", "--url", self.url, "--model-url", self.model_url, "--model", "absent-model")[0], 1)

    def test_4_runbook(self):
        self.assertEqual(self.cli("verify", "--url", self.url)[0], 0)
        output = self.root / "RUNBOOK.md"
        code, out = self.cli("runbook", "--output", str(output))
        self.assertEqual(code, 0)
        text = output.read_text()
        self.assertIn(f"# Handover runbook: {self.project}", text)
        self.assertIn("| web | python:3.12-slim |", text)
        self.assertIn(f"{self.project}_pgdata", text)
        self.assertNotIn("(not created yet)", text)
        self.assertIn("127.0.0.1:", text)
        self.assertIn("Latest acceptance verification", text)
        self.assertNotIn("No verification recorded", text)
        default_code, printed = self.cli("runbook")
        self.assertEqual(default_code, 0)
        self.assertEqual(Path(printed.strip()).name, "RUNBOOK.md")
        self.assertTrue(Path(printed.strip()).is_file())


if __name__ == "__main__":
    unittest.main()
