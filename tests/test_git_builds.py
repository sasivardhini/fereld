"""A repository is built with its own files only, and becomes a running app."""
import os
import shutil
import subprocess
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from control_plane.build_runner import build_image_plan
from control_plane.hosting import HostingPlatform
from tests._isolated_db import IsolatedDatabaseTestCase

APP = """
from http.server import BaseHTTPRequestHandler, HTTPServer
class App(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers(); self.wfile.write(open("/message").read().encode())
HTTPServer(("", 8080), App).serve_forever()
"""


class BuildPlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / "repo"
        (self.repo / "app").mkdir(parents=True)
        (self.root / "server-key").write_text("private")

    def compose(self, text, name="compose.yaml"):
        (self.repo / name).write_text(text)
        return build_image_plan(repo_dir=str(self.repo), image_tag="a:1", build_type="compose")

    def test_dockerfile_is_the_one_in_the_repository(self):
        plan = build_image_plan(repo_dir=str(self.repo), image_tag="a:1")
        self.assertEqual(plan[-5:], ["-f", str(self.repo / "Dockerfile"), "-t", "a:1", str(self.repo)])

    def test_links_and_paths_cannot_leave_the_repository(self):
        (self.repo / "Dockerfile").symlink_to(self.root / "server-key")
        with self.assertRaisesRegex(ValueError, "outside the repository"):
            build_image_plan(repo_dir=str(self.repo), image_tag="a:1")
        (self.repo / "out").symlink_to(self.root)
        for build in (str(self.root), "..", "out", "{context: ., dockerfile: ../server-key}", "{context: /}"):
            with self.subTest(build=build), self.assertRaisesRegex(ValueError, "outside the repository"):
                self.compose(f"services: {{web: {{build: {build}}}}}")

    def test_compose_builds_one_service_with_known_settings(self):
        plan = self.compose("services: {db: {image: postgres}, web: {build: {context: app, args: {A: 1, B: true}, target: prod}}}")
        self.assertEqual(plan[:4], ["docker", "buildx", "build", "--load"])
        self.assertEqual(plan[4:], ["-f", str(self.repo / "app/Dockerfile"), "-t", "a:1", "--build-arg", "A=1",
                                    "--build-arg", "B=true", "--target", "prod", str(self.repo / "app")])

    def test_other_compose_settings_are_refused(self):
        for build in ("{context: ., secrets: [key]}", "{context: ., additional_contexts: {x: /}}", "{context: ., ssh: [default]}",
                      "{context: ., network: host}", "{dockerfile_inline: FROM scratch}", "{context: ., args: [FERELD_API_KEY]}",
                      "{context: ., args: {A: '${FERELD_API_KEY}'}}", "{context: ., args: {A: null}}", "{context: ., target: --push}",
                      "{context: ., args: {--push: 1}}", "7"):
            with self.subTest(build=build), self.assertRaises(ValueError):
                self.compose(f"services: {{web: {{build: {build}}}}}")
        for text in ("services: {a: {build: .}, b: {build: .}}", "services: {a: {image: x}}", "services: [", "[]", "services: null"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                self.compose(text)


@unittest.skipUnless(os.getenv("FERELD_LIVE_DOCKER") == "1", "set FERELD_LIVE_DOCKER=1 with Docker running")
class LiveGitBuildTests(IsolatedDatabaseTestCase):
    def test_a_push_becomes_a_running_app(self):
        repo = Path(self._tmp.name) / "site"
        (repo / "app").mkdir(parents=True)
        (repo / "app/server.py").write_text(APP)
        dockerfile = "FROM python:3.10-slim\nARG WORD\nCOPY server.py /server.py\nRUN printf %s \"$WORD\" > /message\nCMD [\"python\", \"/server.py\"]\n"
        (repo / "app/Dockerfile").write_text(dockerfile)
        (repo / "compose.yaml").write_text("services: {web: {build: {context: app, args: {WORD: from-compose}}}}\n")
        (repo / "Dockerfile").write_text(dockerfile.replace("COPY server.py", "COPY app/server.py").replace("ARG WORD", "ARG WORD=from-dockerfile"))
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com"]
        for command in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "first"]):
            subprocess.run([*git, *command], check=True)
        sha = subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
        env = {"FERELD_ALLOW_LOCAL_GIT": "1", "FERELD_HOSTING_RUNTIME": "docker",
               "FERELD_GATEWAY_CONFIG_PATH": str(Path(self._tmp.name) / "Caddyfile")}
        for build_type in ("dockerfile", "compose"):
            with self.subTest(build_type=build_type), patch.dict(os.environ, env):
                project = HostingPlatform.create_project("org-live", f"p-{build_type}")
                app = HostingPlatform.create_app("org-live", project["project_id"], project["default_env_id"], f"live-{build_type}",
                                                 git_url=str(repo), build_type=build_type, healthcheck_path="/")
                self.addCleanup(self.remove, app["app_id"], f"fereld/live-{build_type}:{sha[:12]}")
                queued = HostingPlatform.trigger_webhook_deployments(
                    "push", {"ref": "refs/heads/main", "after": sha, "repository": {"html_url": str(repo)}})
                self.assertIn(app["app_id"], [job["app_id"] for job in queued])
                HostingPlatform.process_pending_webhook_deployments()
                name = subprocess.check_output(["docker", "ps", "--filter", f"name={app['app_id']}", "--format", "{{.Names}}"], text=True).strip()
                self.assertTrue(name, "no container is running")
                port = subprocess.check_output(["docker", "port", name, "8080"], text=True).strip().rsplit(":", 1)[1]
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as response:
                    self.assertEqual(response.read().decode(), f"from-{build_type}")

    def remove(self, app_id, image):
        network = HostingPlatform.org_network_name("org-live")
        docker = shutil.which("docker")
        names = subprocess.check_output([docker, "ps", "-aq", "--filter", f"name={app_id}"], text=True).split()
        for command in (["rm", "-f", *names], ["rmi", "-f", image], ["network", "rm", network]):
            subprocess.run([docker, *command], check=False, capture_output=True)
