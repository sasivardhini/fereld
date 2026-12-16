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
        # Managed templates own their volume (deploy rejects volumes on them); data migration is an action.
        self.assertNotIn("volumes", services["db"])
        self.assertIn("migrate data from Compose volume 'pgdata'", preview)
        web = services["web"]
        self.assertEqual(web["image"], "ghcr.io/acme/web:1.2")  # ${TAG:-1.2} default
        self.assertEqual(web["port"], 8000)
        self.assertEqual(web["depends_on"], ["db", "cache"])
        # URLs pointing at a managed database become references that deploy resolves to the managed URI.
        self.assertEqual(web["env"], {"DATABASE_URL": "${services.db.uri}", "REDIS_URL": "${services.cache.uri}", "LOG_LEVEL": "info"})
        self.assertEqual(web["secrets"], [{"name": "shop-web", "keys": ["STRIPE_API_KEY"]}])
        self.assertEqual(plan["actions"][-1]["config"]["service_uris"], {"DATABASE_URL": "db", "REDIS_URL": "cache"})
        self.assertLess(plan["order"].index("db"), plan["order"].index("web"))
        self.assertLess(plan["order"].index("cache"), plan["order"].index("web"))
        self.assertEqual({a["service"]: a["kind"] for a in plan["actions"]},
                         {"db": "managed_service", "cache": "managed_service", "web": "app"})
        self.assertIn("fereld secret set shop-web STRIPE_API_KEY=<value>\n", preview)
        self.assertNotIn("DATABASE_URL=<value>", preview)
        self.assertIn("env DATABASE_URL (a URL to 'db') became ${services.db.uri}", preview)
        self.assertIn("NEW empty volume", preview)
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
        self.assertEqual((api["cpu"], api["memory"]), (1.5, "512m"))
        self.assertEqual((parsed["services"]["worker"]["cpu"], parsed["services"]["worker"]["memory"]), (2, "1g"))
        self.assertEqual(api["secrets"], [{"name": "build-app-api", "keys": ["SECRET_KEY"]},
                                          {"name": "jwt-signing", "keys": ["JWT_KEY"]}])
        # Deploy rejects bind mounts, so they are not written but listed as an action.
        self.assertNotIn("bind", str(api["volumes"]))
        self.assertIn("bind mount ./config -> /srv/api/config was not converted", preview)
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
        self.assertNotIn("volumes", services["mysql"])
        self.assertEqual(services["app"]["volumes"], [{"volume": "uploads", "target": "/app/uploads"},
                                                      {"volume": "cache", "target": "/app/.cache"}])
        self.assertIn("app.volumes: anonymous volume /tmp is not persistent", preview)
        # A database with an init-script bind mount must not be silently turned into a template.
        legacy = services["legacy_pg"]
        self.assertNotIn("template", legacy)
        self.assertEqual(legacy["image"], "postgres:17-alpine")
        self.assertIn("bind mount ./initdb -> /docker-entrypoint-initdb.d was not converted", preview)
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
        # Everything converted here is applied by deploy, so nothing is listed as kept-but-ignored.
        self.assertNotIn("Kept in fereld.yaml but NOT applied", preview)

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

    def test_compose_byte_units_become_manifest_memory(self):
        for given, want in (("128mb", "128m"), ("1GB", "1g"), ("512M", "512m"), ("8192KB", "8192k"), ("1.5g", "1.5g"),
                            (268435456, "268435456")):
            res = self.convert(f"services:\n  a:\n    image: x\n    mem_limit: {given}\n")
            self.assertEqual(res.manifest["services"]["a"]["memory"], want)
            parse_manifest(yaml.safe_dump(res.manifest))
        res = self.convert("services:\n  a:\n    image: x\n    mem_limit: lots\n")
        self.assertNotIn("memory", res.manifest["services"]["a"])
        self.assertTrue(any("a.memory" in u for u in res.unsupported))

    def test_third_party_registry_postgres_is_not_a_template(self):
        res = self.convert("services:\n  db:\n    image: quay.io/someone/postgres:16\n")
        self.assertNotIn("template", res.manifest["services"]["db"])
        res = self.convert("services:\n  db:\n    image: bitnami/postgresql:16\n")
        self.assertNotIn("template", res.manifest["services"]["db"])

    def test_dependency_on_unknown_service_is_fatal(self):
        res = self.convert("services:\n  a:\n    image: x\n    depends_on: [ghost]\n")
        self.assertFalse(res.ok)
        self.assertIn("unknown service 'ghost'", res.fatal[0])

    def test_every_documented_fatal_construct(self):
        cases = {
            "privileged": "    privileged: true\n",
            "network_mode": "    network_mode: host\n",
            "pid": "    pid: host\n",
            "ipc": "    ipc: host\n",
            "devices": "    devices: ['/dev/fuse']\n",
            "volumes_from": "    volumes_from: [b]\n",
            "extends": "    extends: {service: b}\n",
            "configs": "    configs: [c]\n",
            "env_file": "    env_file: does-not-exist.env\n",
            "secrets": "    secrets: [undefined_secret]\n",
        }
        for field, snippet in cases.items():
            with self.subTest(field=field):
                res = self.convert("services:\n  a:\n    image: x\n" + snippet + "  b:\n    image: y\n")
                self.assertFalse(res.ok)
                self.assertTrue(any(f.startswith(f"a.{field}") for f in res.fatal), res.fatal)
        res = self.convert("include: [other.yml]\nservices:\n  a:\n    image: x\n")
        self.assertIn("top-level 'include'", res.fatal[0])
        self.assertTrue(self.convert("services:\n  a:\n    image: x\n    env_file:\n"
                                     "      - path: nope.env\n        required: false\n").ok)

    def test_every_documented_ignored_field_is_listed(self):
        fields = {
            "restart": "always", "container_name": "c", "hostname": "h", "labels": {"a": "b"},
            "logging": {"driver": "none"}, "profiles": ["p"], "extra_hosts": ["a:1.2.3.4"], "dns": ["8.8.8.8"],
            "tmpfs": ["/run"], "cap_add": ["NET_ADMIN"], "cap_drop": ["ALL"], "security_opt": ["no-new-privileges"],
            "ulimits": {"nofile": 1024}, "sysctls": {"net.core.somaxconn": 1024}, "platform": "linux/amd64",
            "pull_policy": "always", "init": True, "stop_signal": "SIGINT", "stop_grace_period": "5s",
            "shm_size": "1g", "scale": 2, "made_up_field": 1,
        }
        res = self.convert(yaml.safe_dump({"version": "3.9", "services": {"a": {"image": "x", **fields}}}))
        self.assertTrue(res.ok, res.fatal)
        self.assertEqual(res.manifest["services"]["a"], {"image": "x"})
        for field in fields:
            with self.subTest(field=field):
                self.assertTrue(any(u.startswith(f"a.{field}:") for u in res.unsupported), res.unsupported)
        self.assertTrue(any(u.startswith("top-level 'version'") for u in res.unsupported))

    def test_secret_from_environment_definition(self):
        res = self.convert("services:\n  a:\n    image: x\n    secrets: [api]\n"
                           "secrets:\n  api:\n    environment: API_SECRET_VALUE\n")
        self.assertTrue(res.ok, res.fatal)
        self.assertEqual(res.manifest["services"]["a"]["secrets"], [{"name": "api", "keys": ["API"]}])
        self.assertIn('fereld secret set api API="$API_SECRET_VALUE"', res.secret_commands)

    def test_database_with_extra_settings_stays_plain(self):
        res = self.convert("services:\n  db:\n    image: postgres:17\n    environment:\n"
                           "      POSTGRES_PASSWORD: pw-unit-1234\n      PGDATA: /var/lib/postgresql/data/pg\n      TZ: UTC\n")
        self.assertNotIn("template", res.manifest["services"]["db"])
        self.assertIn("PGDATA", res.services["db"]["notes"][0])
        res = self.convert("services:\n  db:\n    image: postgres:17\n    environment:\n      TZ: UTC\n"
                           "    ports: ['5432:5432']\n")
        self.assertEqual(res.manifest["services"]["db"], {"template": "postgres"})
        res = self.convert("services:\n  db:\n    image: postgres\n    volumes: [data:/srv/pg]\n")
        self.assertNotIn("template", res.manifest["services"]["db"])

    def test_secret_name_rules_and_pgvector(self):
        from fereld.compose_import import looks_secret
        for name in ("DB_PASSWORD", "db_passwd", "JWT_SECRET", "GITHUB_TOKEN", "API_KEY", "GCP_CREDENTIALS",
                     "SSH_PRIVATE", "CACHE_KEY_PREFIX"):
            self.assertTrue(looks_secret(name), name)
        for name in ("LOG_LEVEL", "PORT", "DATABASE_HOST"):
            self.assertFalse(looks_secret(name, "plain"), name)
        res = self.convert("services:\n  v:\n    image: pgvector/pgvector:pg17\n")
        self.assertEqual(res.manifest["services"]["v"], {"template": "pgvector"})

    def test_input_errors_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "bad.yml")
            Path(bad).write_text("services: [unclosed\n", encoding="utf-8")
            buf = io.StringIO()
            self.assertEqual(run_import(_args(bad, "-o", os.path.join(tmp, "o.yaml")), environ={}, out=buf), EXIT_USAGE)
            self.assertIn("invalid YAML", buf.getvalue())
            good = str(FIXTURES / "healthchecks" / "docker-compose.yml")
            buf = io.StringIO()
            self.assertEqual(run_import(_args(good, "--env-file", os.path.join(tmp, "missing.env"), "--dry-run"),
                                        environ={}, out=buf), EXIT_USAGE)
            self.assertEqual(run_import(_args(os.path.join(tmp, "nope.yml")), environ={}, out=io.StringIO()), EXIT_USAGE)


if __name__ == "__main__":
    unittest.main()
