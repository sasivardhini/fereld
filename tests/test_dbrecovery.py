import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from fereld import dbrecovery as recovery
from fereld.hosting import add_host_parser, hardening_override, run_host

LIVE = os.environ.get("FERELD_LIVE_DOCKER") == "1" and shutil.which("docker") is not None


class UnitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        patcher = patch.dict(os.environ, {"FERELD_HOST_STATE_DIR": temp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_engine_detection(self):
        cases = {
            "postgres:17": "postgres", "pgvector/pgvector:pg17": "postgres", "postgis/postgis:16-3.4": "postgres",
            "timescale/timescaledb:latest-pg16": "postgres", "mariadb:11": "mariadb", "mysql:8.4": "mysql",
            "mongo:8.0": "mongo", "redis:7": None, "nginx:alpine": None, "myapp-web": None,
            "bitnami/postgresql:16": "postgres", "public.ecr.aws/supabase/postgres:17.6.1.075": "postgres",
            "postgres@sha256:" + "a" * 64: "postgres",
            "postgrest/postgrest:v12.2.12": None, "prometheuscommunity/postgres-exporter:v0.15.0": None,
            "supabase/postgres-meta:v0.84.2": None, "ollama/ollama:0.12.6": None,
        }
        for image, engine in cases.items():
            self.assertEqual(recovery.detect_engine(image), engine, image)

    def test_data_services_and_named_volumes(self):
        config = {
            "services": {
                "db": {"image": "postgres:17", "volumes": [{"type": "volume", "source": "pgdata", "target": "/var/lib/postgresql/data"}]},
                "web": {"image": "app", "volumes": [{"type": "bind", "source": "/srv", "target": "/srv"},
                                                     {"type": "volume", "source": "uploads", "target": "/up"}]},
            },
            "volumes": {"pgdata": {"name": "demo_pgdata"}, "uploads": {"name": "demo_uploads"}},
        }
        self.assertEqual(recovery.data_services(config), {"db": "postgres"})
        self.assertEqual(recovery.named_volumes(config), [
            ("db", "pgdata", "demo_pgdata", "/var/lib/postgresql/data"), ("web", "uploads", "demo_uploads", "/up")])

    def test_hardening_fills_gaps_only(self):
        config = {"services": {
            "web": {"image": "app"},
            "db": {"image": "postgres", "restart": "always", "extra_hosts": ["host.docker.internal=10.0.0.1"]},
            "host": {"image": "x", "network_mode": "host", "deploy": {"restart_policy": {"condition": "on-failure"}}},
        }}
        override = hardening_override(config)
        self.assertEqual(override, {"services": {"web": {
            "restart": "unless-stopped", "extra_hosts": ["host.docker.internal:host-gateway"]}}})
        self.assertEqual(hardening_override({"services": {}}), {})

    def test_compare_counts_reports_every_table(self):
        checks = recovery.compare_counts({"a": 1, "b": 2}, {"a": 1, "c": 3})
        self.assertEqual([(c["name"], c["passed"]) for c in checks],
                         [("rows:a", True), ("rows:b", False), ("rows:c", False)])

    def test_signed_report_detects_tampering(self):
        report = recovery.sign_report({"id": "x", "passed": True, "total_seconds": 1.5})
        self.assertTrue(recovery.verify_report(report))
        report["passed"] = False
        self.assertFalse(recovery.verify_report(report))

    def test_get_backup_rejects_bad_ids_and_corruption(self):
        with self.assertRaises(ValueError):
            recovery.get_backup("demo", "../etc")
        state = Path(os.environ["FERELD_HOST_STATE_DIR"]) / "p"
        with patch.object(recovery, "_project_dir", return_value=state):
            directory = state / "backups" / ("a" * 32)
            directory.mkdir(parents=True)
            dump = directory / "db.postgres.dump"
            dump.write_bytes(b"data")
            meta = {"id": "a" * 32, "file": str(dump), "sha256": recovery._sha256(dump)}
            (directory / "meta.json").write_text(json.dumps(meta))
            self.assertEqual(recovery.get_backup("p", "a" * 32)["id"], "a" * 32)
            dump.write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "checksum"):
                recovery.get_backup("p", "a" * 32)

    def test_live_restore_requires_yes(self):
        parser = argparse.ArgumentParser()
        add_host_parser(parser.add_subparsers(dest="command"))
        with tempfile.NamedTemporaryFile(suffix=".yaml") as manifest:
            args = parser.parse_args(["host", "db-restore", "--project", "demo", "--file", manifest.name,
                                      "--backup", "a" * 32, "--target", "live"])
            with patch.object(recovery, "restore_live") as live:
                self.assertEqual(run_host(args), 1)
                live.assert_not_called()


def _docker(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


@unittest.skipUnless(LIVE, "set FERELD_LIVE_DOCKER=1 with Docker available")
class LiveRecoveryTests(unittest.TestCase):
    """Real Docker: deploy a stack, write data, back up, drill, break data, restore."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        patcher = patch.dict(os.environ, {"FERELD_HOST_STATE_DIR": str(self.dir / "state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.parser = argparse.ArgumentParser()
        add_host_parser(self.parser.add_subparsers(dest="command"))

    def host(self, *argv):
        return run_host(self.parser.parse_args(["host", *argv]))

    def stack(self, project, compose):
        manifest = self.dir / f"{project}.yaml"
        manifest.write_text(compose)

        def down():
            subprocess.run(["docker", "compose", "-p", project, "-f", str(manifest), "down", "-v", "--remove-orphans"],
                           capture_output=True)
            for cid in _docker("ps", "-aq", "--filter", "label=dev.fereld.drill=1", check=False).stdout.split():
                _docker("rm", "-f", "-v", cid, check=False)
        self.addCleanup(down)
        self.assertEqual(self.host("deploy", "--project", project, "--file", str(manifest), "--wait-timeout", "180"), 0)
        return str(manifest)

    def exec_sql(self, project, manifest, service, *cmd):
        cid = recovery.container_id(project, manifest, service)
        return _docker("exec", cid, *cmd).stdout.strip()

    def wait_pg(self, project, manifest):
        for _ in range(60):
            cid = recovery.container_id(project, manifest, "db")
            if recovery._ready("postgres", cid):
                return
            time.sleep(1)
        self.fail("postgres not ready")

    def test_postgres_backup_drill_and_live_restore(self):
        project = "fereld-rec-pg"
        manifest = self.stack(project, """
services:
  db:
    image: postgres:17-alpine
    environment: {POSTGRES_USER: app, POSTGRES_PASSWORD: s3cret, POSTGRES_DB: shop}
    volumes: [pgdata:/var/lib/postgresql/data]
  web:
    image: alpine:3.20
    command: ["sh", "-c", "sleep infinity"]
volumes: {pgdata: {}}
""")
        self.wait_pg(project, manifest)
        psql = ("psql", "-U", "app", "-d", "shop", "-v", "ON_ERROR_STOP=1", "-c")
        self.exec_sql(project, manifest, "db", *psql,
                      "create table orders(id serial primary key, total int); "
                      "insert into orders(total) select g from generate_series(1,5000) g; "
                      "create schema billing; create table billing.invoices(id int); insert into billing.invoices values (1),(2),(3);")

        # Hardening: restart policy and host.docker.internal on every service.
        cid = recovery.container_id(project, manifest, "web")
        inspect = json.loads(_docker("inspect", cid).stdout)[0]["HostConfig"]
        self.assertEqual(inspect["RestartPolicy"]["Name"], "unless-stopped")
        self.assertTrue(any(h.startswith("host.docker.internal:") for h in inspect["ExtraHosts"] or []))

        self.assertEqual(self.host("db-backup", "--project", project, "--file", manifest), 0)
        backups = recovery.list_backups(project)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0]["row_counts"]["shop:public.orders"], 5000)
        self.assertEqual(backups[0]["row_counts"]["shop:billing.invoices"], 3)

        reports = recovery.drill(project, manifest, backup_id=backups[0]["id"])
        self.assertTrue(reports[0]["passed"], reports[0]["checks"])
        self.assertTrue(recovery.verify_report(reports[0]))
        self.assertTrue(any(c["name"] == "rows:shop:public.orders" and c["passed"] for c in reports[0]["checks"]))
        self.assertEqual(_docker("ps", "-aq", "--filter", "label=dev.fereld.drill=1").stdout.strip(), "")

        # Disaster: rows deleted. Live restore brings them back and keeps a safety backup.
        self.exec_sql(project, manifest, "db", *psql, "delete from orders where id > 10; drop table billing.invoices;")
        result = recovery.restore_live(project, manifest, backups[0]["id"])
        self.assertTrue(result["passed"], result["checks"])
        self.assertEqual(self.exec_sql(project, manifest, "db", "psql", "-U", "app", "-d", "shop", "-tAc",
                                       "select count(*) from orders"), "5000")
        self.assertEqual(self.exec_sql(project, manifest, "db", "psql", "-U", "app", "-d", "shop", "-tAc",
                                       "select count(*) from billing.invoices"), "3")
        self.assertIn(result["safety_backup"], [b["id"] for b in recovery.list_backups(project)])

        # A redeploy takes a pre-deploy snapshot of the running database.
        self.assertEqual(self.host("deploy", "--project", project, "--file", manifest), 0)
        self.assertIn("pre-deploy", [b["reason"] for b in recovery.list_backups(project)])

    def test_drill_fails_on_corrupt_restore(self):
        project = "fereld-rec-bad"
        manifest = self.stack(project, """
services:
  db:
    image: postgres:17-alpine
    environment: {POSTGRES_PASSWORD: pw}
""")
        self.wait_pg(project, manifest)
        self.exec_sql(project, manifest, "db", "psql", "-U", "postgres", "-c", "create table t(x int); insert into t values (1),(2);")
        meta = recovery.backup_service(project, manifest, "db")
        # Claim more rows than were dumped: the drill must catch the mismatch.
        meta_path = Path(meta["file"]).parent / "meta.json"
        bad = json.loads(meta_path.read_text())
        bad["row_counts"]["postgres:public.t"] = 3
        meta_path.write_text(json.dumps(bad))
        report = recovery.drill(project, manifest, backup_id=meta["id"])[0]
        self.assertFalse(report["passed"])
        self.assertEqual(self.host("drill", "--project", project, "--file", manifest, "--backup", meta["id"]), 1)

    def test_mariadb_and_mongo_drills(self):
        project = "fereld-rec-multi"
        manifest = self.stack(project, """
services:
  maria:
    image: mariadb:11
    environment: {MARIADB_ROOT_PASSWORD: rootpw, MARIADB_DATABASE: crm}
  mongo:
    image: mongo:8.0
    environment: {MONGO_INITDB_ROOT_USERNAME: root, MONGO_INITDB_ROOT_PASSWORD: rootpw}
""")
        for _ in range(90):
            ok = all(recovery._ready(e, recovery.container_id(project, manifest, s))
                     for s, e in (("maria", "mariadb"), ("mongo", "mongo")))
            if ok:
                break
            time.sleep(1)
        cid = recovery.container_id(project, manifest, "maria")
        _docker("exec", cid, "mariadb", "-uroot", "-prootpw", "crm", "-e",
                "create table leads(id int); insert into leads values (1),(2),(3),(4);")
        cid = recovery.container_id(project, manifest, "mongo")
        _docker("exec", cid, "mongosh", "--quiet", "-u", "root", "-p", "rootpw", "--authenticationDatabase", "admin",
                "--eval", "db.getSiblingDB('app').notes.insertMany([{a:1},{a:2}])")
        reports = recovery.drill(project, manifest)
        by_engine = {r["engine"]: r for r in reports}
        self.assertTrue(by_engine["mariadb"]["passed"], by_engine["mariadb"]["checks"])
        self.assertTrue(by_engine["mongo"]["passed"], by_engine["mongo"]["checks"])
        self.assertIn({"name": "rows:crm.leads", "passed": True, "detail": "expected 4, restored 4"}, by_engine["mariadb"]["checks"])
        self.assertIn({"name": "rows:app.notes", "passed": True, "detail": "expected 2, restored 2"}, by_engine["mongo"]["checks"])

    def test_volume_backup_drill(self):
        project = "fereld-rec-vol"
        manifest = self.stack(project, """
services:
  web:
    image: alpine:3.20
    command: ["sh", "-c", "mkdir -p /up/a && echo hi > /up/a/1.txt && echo yo > /up/2.txt && sleep infinity"]
    volumes: [uploads:/up]
volumes: {uploads: {}}
""")
        time.sleep(2)
        with self.assertRaisesRegex(ValueError, "--volumes"):
            recovery.backup_project(project, manifest)
        metas = recovery.backup_project(project, manifest, include_volumes=True)
        self.assertEqual([m["engine"] for m in metas], ["volume"])
        report = recovery.drill(project, manifest, backup_id=metas[0]["id"])[0]
        self.assertTrue(report["passed"], report["checks"])
        self.assertIn({"name": "files", "passed": True, "detail": "expected 2, restored 2"}, report["checks"])


if __name__ == "__main__":
    unittest.main()
