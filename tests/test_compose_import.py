"""`fereld import compose`: Compose fixtures -> fereld.yaml validated by the real manifest parser/planner."""
import argparse
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from control_plane.hosting import SERVICE_TEMPLATES  # noqa: E402
from control_plane.manifest import parse_manifest, plan_manifest  # noqa: E402
from fereld.compose_import import EXIT_FATAL, EXIT_OK, EXIT_USAGE, add_import_parser, convert_compose, run_import  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "compose"

# Every plaintext secret planted in the fixtures. None may reach fereld.yaml or the preview.
PLANTED_SECRETS = [
    "pg-fixture-pass-7781",
    "sk_test_fixture_stripe_5521",
    "build-arg-fixture-token-9931",
    "django-fixture-secret-4410",
    "jwt-fixture-file-secret-8812",
    "aws-fixture-secret-3307",
    "smtp-fixture-pass-6620",
    "api-token-from-envfile-1189",
    "mysql-fixture-root-2201",
    "legacy-pg-fixture-5530",
]


def _args(*argv):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    add_import_parser(sub)
    return parser.parse_args(["import", "compose", *argv])


class ComposeImportFixtureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_fixture(self, name, *extra, environ=None):
        out_path = os.path.join(self.tmp.name, f"{name}.fereld.yaml")
        buf = io.StringIO()
        code = run_import(_args(str(FIXTURES / name / "docker-compose.yml"), "-o", out_path, *extra),
                          environ=environ or {}, out=buf)
        written = Path(out_path).read_text(encoding="utf-8") if os.path.exists(out_path) else None
        return code, buf.getvalue(), written

    def assert_valid_and_redacted(self, written, preview):
        parsed = parse_manifest(written)
        plan = plan_manifest(parsed)
        self.assertEqual(set(plan["order"]), set(parsed["services"]))
        for action in plan["actions"]:
            if action["kind"] == "managed_service":
                self.assertIn(action["template"], SERVICE_TEMPLATES)
        for secret in PLANTED_SECRETS:
            self.assertNotIn(secret, written)
            self.assertNotIn(secret, preview)
        return parsed, plan

    def test_planted_secrets_exist_in_fixtures(self):
        corpus = "".join(p.read_text(encoding="utf-8") for p in FIXTURES.rglob("*") if p.is_file())
        for secret in PLANTED_SECRETS:
            self.assertIn(secret, corpus)

    def test_web_postgres_redis(self):
        code, preview, written = self.run_fixture("web_postgres_redis")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, plan = self.assert_valid_and_redacted(written, preview)
        services = parsed["services"]
        self.assertEqual(parsed["name"], "shop")
        self.assertEqual(services["db"]["template"], "postgres")
        self.assertEqual(services["cache"]["template"], "redis")
        self.assertEqual(services["db"]["volumes"], [{"volume": "pgdata", "target": "/var/lib/postgresql/data"}])
        web = services["web"]
        self.assertEqual(web["image"], "ghcr.io/acme/web:1.2")  # ${TAG:-1.2} default
        self.assertEqual(web["port"], 8000)
        self.assertEqual(web["depends_on"], ["db", "cache"])
        self.assertEqual(web["env"], {"REDIS_URL": "redis://cache:6379/0", "LOG_LEVEL": "info"})
        self.assertEqual(web["secrets"], [{"name": "shop-web", "keys": ["DATABASE_URL", "STRIPE_API_KEY"]}])
        self.assertLess(plan["order"].index("db"), plan["order"].index("web"))
        self.assertLess(plan["order"].index("cache"), plan["order"].index("web"))
        self.assertEqual({a["service"]: a["kind"] for a in plan["actions"]},
                         {"db": "managed_service", "cache": "managed_service", "web": "app"})
        self.assertIn("fereld secret set shop-web DATABASE_URL=<value> STRIPE_API_KEY=<value>", preview)
        self.assertIn("NEW empty Fereld volume", preview)
        self.assertIn("major version", preview)  # postgres:16 -> managed postgres 17
        self.assertIn("web.ports: extra port 9000:9000 dropped", preview)
        self.assertIn("web.networks (front): not needed", preview)
        self.assertIn("web.restart:", preview)

    def test_build_based_app(self):
        code, preview, written = self.run_fixture("build_app")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, plan = self.assert_valid_and_redacted(written, preview)
        api = parsed["services"]["api"]
        self.assertEqual(api["build"], {"context": "./api", "dockerfile": "Dockerfile.prod", "args": {"PYTHON_VERSION": "3.12"}})
        self.assertEqual(parsed["services"]["worker"]["build"], {"context": "./worker"})
        self.assertEqual(api["command"], ["gunicorn", "app:create_app()", "-b", "0.0.0.0:8080"])
        self.assertEqual(api["entrypoint"], "/docker-entrypoint.sh")
        self.assertEqual(api["port"], 8080)
        self.assertEqual((api["cpu"], api["memory"]), (1.5, "512M"))
        self.assertEqual((parsed["services"]["worker"]["cpu"], parsed["services"]["worker"]["memory"]), (2, "1g"))
        self.assertEqual(api["secrets"], [{"name": "build-app-api", "keys": ["SECRET_KEY"]},
                                          {"name": "jwt-signing", "keys": ["JWT_KEY"]}])
        self.assertIn({"bind": "./config", "target": "/srv/api/config", "read_only": True}, api["volumes"])
        self.assertIn({"volume": "static", "target": "/srv/api/static"}, api["volumes"])
        build_actions = {a["service"]: a for a in plan["actions"]}
        self.assertEqual(build_actions["api"]["build"]["context"], "./api")
        self.assertIsNone(build_actions["api"]["image"])
        self.assertIn("live deploy requires an 'image'", preview)
        self.assertIn("api.build.args.PIP_INDEX_TOKEN: looks like a secret", preview)
        self.assertIn("api.build.target: not supported", preview)
        self.assertIn('fereld secret set jwt-signing JWT_KEY="$(cat ./secrets/jwt.pem)"', preview)

    def test_environment_list_and_map_forms_with_env_file(self):
        code, preview, written = self.run_fixture(
            "env_forms", "--env-file", str(FIXTURES / "env_forms" / "vars.env"), environ={"APP_MODE": "staging"})
        self.assertEqual(code, EXIT_OK, preview)
        parsed, _ = self.assert_valid_and_redacted(written, preview)
        listform, mapform = parsed["services"]["listform"], parsed["services"]["mapform"]
        self.assertEqual(listform["env"], {
            "TZ": "UTC", "LOG_FORMAT": "json",  # from env_file
            "MODE": "staging",  # shell environment beats the default
            "REGION": "eu-west-1",  # from --env-file
            "PRICE": "$5",  # $$ escape
            "EMPTY_DEFAULT": "fallback",
        })
        self.assertEqual(listform["secrets"], [{"name": "env-forms-listform", "keys": ["SMTP_PASSWORD", "AWS_SECRET_ACCESS_KEY"]}])
        self.assertEqual(mapform["env"], {"DEBUG": "false", "WORKERS": "4", "SHARED_HOST": "localhost"})
        self.assertEqual(mapform["secrets"], [{"name": "env-forms-mapform", "keys": ["API_TOKEN"]}])
        self.assertEqual(mapform["command"], 'sh -c "echo $HOME"')
        self.assertIn("listform.environment.FEATURE_FLAGS: no value", preview)
        self.assertIn("mapform.environment.NOTHING: no value", preview)

    def test_missing_interpolation_variable_is_reported(self):
        empty = os.path.join(self.tmp.name, "empty.env")
        Path(empty).write_text("", encoding="utf-8")
        code, preview, written = self.run_fixture("env_forms", "--env-file", empty)
        self.assertEqual(code, EXIT_OK, preview)
        self.assertIn("${REGION}: variable is not set", preview)
        self.assertEqual(yaml.safe_load(written)["services"]["listform"]["env"]["REGION"], "")

    def test_named_volumes_and_databases(self):
        code, preview, written = self.run_fixture("named_volumes")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, _ = self.assert_valid_and_redacted(written, preview)
        services = parsed["services"]
        self.assertEqual(services["mysql"]["template"], "mysql")
        self.assertEqual(services["mongo"]["template"], "mongodb")
        self.assertEqual(services["maria"]["template"], "mariadb")  # docker.io/library/ prefix recognised
        self.assertEqual(services["mysql"]["volumes"], [{"volume": "mysqldata", "target": "/var/lib/mysql"}])
        self.assertEqual(services["app"]["volumes"], [{"volume": "uploads", "target": "/app/uploads"},
                                                      {"volume": "cache", "target": "/app/.cache"}])
        self.assertIn("app.volumes: anonymous volume /tmp is not persistent", preview)
        # A database with an init-script bind mount must not be silently turned into a template.
        legacy = services["legacy_pg"]
        self.assertNotIn("template", legacy)
        self.assertEqual(legacy["image"], "postgres:17-alpine")
        self.assertIn({"bind": "./initdb", "target": "/docker-entrypoint-initdb.d", "read_only": True}, legacy["volumes"])
        self.assertIn({"volume": "legacypg", "target": "/var/lib/postgresql/data"}, legacy["volumes"])
        self.assertIn("kept as a plain container, not the managed 'postgres' template", preview)
        self.assertIn("migrate data from Compose volume 'mysqldata'", preview)

    def test_no_managed_databases_flag(self):
        code, preview, written = self.run_fixture("web_postgres_redis", "--no-managed-databases")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, _ = self.assert_valid_and_redacted(written, preview)
        self.assertEqual(parsed["services"]["db"]["image"], "postgres:16")
        self.assertNotIn("template", parsed["services"]["db"])
        self.assertEqual(parsed["services"]["db"]["secrets"][0]["keys"], ["POSTGRES_PASSWORD"])

    def test_healthchecks_and_depends_on_conditions(self):
        code, preview, written = self.run_fixture("healthchecks")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, plan = self.assert_valid_and_redacted(written, preview)
        api = parsed["services"]["api"]
        self.assertEqual(api["healthcheck"]["test"], ["CMD-SHELL", "curl -fsS http://localhost:8000/healthz || exit 1"])
        self.assertEqual(api["healthcheck"]["retries"], 5)
        self.assertEqual(api["port"], 8000)
        self.assertEqual(api["depends_on"], ["migrate", "cache"])
        self.assertNotIn("healthcheck", parsed["services"]["migrate"])
        self.assertEqual(parsed["services"]["cache"], {"template": "valkey"})
        self.assertEqual(plan["order"][-1], "api")
        self.assertIn("condition: service_completed_successfully) became start ordering only", preview)
        self.assertIn("api.depends_on.cache.restart: restart propagation is not supported", preview)
        self.assertIn("Kept in fereld.yaml but NOT applied", preview)

    def test_fatal_constructs_exit_nonzero_and_write_nothing(self):
        code, preview, written = self.run_fixture("unsupported_fatal")
        self.assertEqual(code, EXIT_FATAL)
        self.assertIsNone(written)
        for expected in ("agent.privileged", "agent.pid", "agent.network_mode: 'host'", "child.extends",
                         "proxy.configs", "top-level 'configs'", "no file written"):
            self.assertIn(expected, preview)

    def test_ignored_fields_are_listed(self):
        code, preview, written = self.run_fixture("unsupported_ignored")
        self.assertEqual(code, EXIT_OK, preview)
        parsed, _ = self.assert_valid_and_redacted(written, preview)
        self.assertEqual(parsed["services"]["gpu"], {"image": "vllm/vllm-openai:v0.7.2", "port": 8000})
        for expected in ("gpu.restart", "gpu.logging", "gpu.container_name", "gpu.labels", "gpu.profiles",
                         "gpu.extra_hosts", "gpu.tmpfs", "udp port 5353:5353", "gpu.deploy.replicas",
                         "reservations.devices", "gpu.networks aliases", "top-level networks (backend)"):
            self.assertIn(expected, preview)

    def test_dry_run_writes_nothing_and_existing_output_is_protected(self):
        code, preview, written = self.run_fixture("healthchecks", "--dry-run")
        self.assertEqual(code, EXIT_OK)
        self.assertIsNone(written)
        self.assertIn("dry run, not written", preview)
        parse_manifest(preview.split("--- fereld.yaml (dry run, not written) ---", 1)[1])
        self.assertEqual(self.run_fixture("healthchecks")[0], EXIT_OK)
        self.assertEqual(self.run_fixture("healthchecks")[0], EXIT_USAGE)  # refuses to overwrite
        self.assertEqual(self.run_fixture("healthchecks", "--force")[0], EXIT_OK)

    def test_cli_entrypoint(self):
        out_path = os.path.join(self.tmp.name, "cli.yaml")
        env = {k: v for k, v in os.environ.items() if k != "POSTGRES_PASSWORD"}
        env["PYTHONPATH"] = str(ROOT / "sdk")
        proc = subprocess.run(
            [sys.executable, "-m", "fereld.cli", "import", "compose",
             str(FIXTURES / "web_postgres_redis" / "docker-compose.yml"), "-o", out_path],
            capture_output=True, text=True, env=env, cwd=self.tmp.name, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        written = Path(out_path).read_text(encoding="utf-8")
        self.assert_valid_and_redacted(written, proc.stdout)
        fatal = subprocess.run(
            [sys.executable, "-m", "fereld.cli", "import", "compose",
             str(FIXTURES / "unsupported_fatal" / "docker-compose.yml"), "-o", os.path.join(self.tmp.name, "f.yaml")],
            capture_output=True, text=True, env=env, cwd=self.tmp.name, timeout=60)
        self.assertEqual(fatal.returncode, 1)
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "f.yaml")))


class ComposeConversionUnitTests(unittest.TestCase):
    def convert(self, text, env=None, **kw):
        return convert_compose(text, base_dir=".", env=env or {}, name="t", **kw)

    def test_interpolation_operators(self):
        res = self.convert(
            "services:\n  a:\n    image: x\n    environment:\n"
            "      A: ${SET:-d}\n      B: ${EMPTY:-d}\n      C: ${EMPTY-d}\n      D: ${UNSET:+alt}\n"
            "      E: ${SET:+alt}\n      F: ${UNSET:-${SET}}\n      G: $SET-suffix\n",
            env={"SET": "v", "EMPTY": ""})
        self.assertEqual(res.manifest["services"]["a"]["env"],
                         {"A": "v", "B": "d", "C": "", "D": "", "E": "alt", "F": "v", "G": "v-suffix"})

    def test_required_variable_is_fatal(self):
        res = self.convert("services:\n  a:\n    image: x:${TAG:?set TAG first}\n")
        self.assertFalse(res.ok)
        self.assertIn("set TAG first", res.fatal[0])

    def test_secret_interpolated_into_command_is_redacted(self):
        res = self.convert(
            "services:\n  cache:\n    image: redis:7\n    command: redis-server --requirepass ${REDIS_PASSWORD}\n",
            env={"REDIS_PASSWORD": "redis-unit-secret-0042"})
        svc = res.manifest["services"]["cache"]
        self.assertNotIn("template", svc)  # custom command keeps it a plain container
        self.assertEqual(svc["command"], "redis-server --requirepass ${REDIS_PASSWORD}")
        self.assertNotIn("redis-unit-secret-0042", yaml.safe_dump(res.manifest))

    def test_url_with_credentials_is_secret_even_without_secret_name(self):
        res = self.convert("services:\n  a:\n    image: x\n    environment:\n      DB: mysql://u:p4ssw0rd@db/x\n")
        self.assertEqual(res.manifest["services"]["a"]["secrets"][0]["keys"], ["DB"])
        self.assertNotIn("env", res.manifest["services"]["a"])

    def test_third_party_registry_postgres_is_not_a_template(self):
        res = self.convert("services:\n  db:\n    image: quay.io/someone/postgres:16\n")
        self.assertNotIn("template", res.manifest["services"]["db"])
        res = self.convert("services:\n  db:\n    image: bitnami/postgresql:16\n")
        self.assertNotIn("template", res.manifest["services"]["db"])

    def test_dependency_on_unknown_service_is_fatal(self):
        res = self.convert("services:\n  a:\n    image: x\n    depends_on: [ghost]\n")
        self.assertFalse(res.ok)
        self.assertIn("unknown service 'ghost'", res.fatal[0])


if __name__ == "__main__":
    unittest.main()
