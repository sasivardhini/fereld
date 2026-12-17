"""Live recovery gate for disposable, Git-backed Compose applications.

Requires a local Docker daemon, Compose v2 with !reset support, Git and Restic.
Creates random project names and removes only those projects' test resources.
The source project is deliberately destroyed after a verified encrypted backup.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import uuid


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, **kwargs)


def output(*args, **kwargs):
    return run(*args, stdout=subprocess.PIPE, **kwargs).stdout.strip()


def resources(project, kind):
    if kind == "container":
        return output("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").splitlines()
    return output("docker", kind, "ls", "-q", "--filter", f"label=com.docker.compose.project={project}").splitlines()


def cleanup(project):
    for kind, command in (("container", ["docker", "rm", "-f"]), ("network", ["docker", "network", "rm"]), ("volume", ["docker", "volume", "rm"])):
        ids = resources(project, kind)
        if ids:
            run(*command, *ids)


def main():
    prefix = "fereld-ci-recovery-" + uuid.uuid4().hex[:12]
    original, recovered, failed = prefix, prefix + "-restored", prefix + "-bad"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        repo = root / "source"
        repo.mkdir()
        password_file = root / "restic-password"
        password_file.write_text(uuid.uuid4().hex + "\n")
        password_file.chmod(0o600)
        env = {
            **os.environ,
            "FERELD_HOST_STATE_DIR": str(root / "state"),
            "RESTIC_REPOSITORY": str(root / "encrypted"),
            "RESTIC_PASSWORD_FILE": str(password_file),
        }

        def cli(project, action, *args):
            return ["fereld", "host", action, "--project", project, *args]

        def host(project, action, *args):
            return output(*cli(project, action, *args), env=env)

        def compose(project, *args):
            return output("docker", "compose", "--project-name", project, "--file", str(repo / "compose.yaml"), *args, env=env)

        run("docker", "pull", "postgres:17-alpine")
        pinned = json.loads(output("docker", "image", "inspect", "postgres:17-alpine"))[0]["RepoDigests"][0]
        # Use the actual pulled digest rather than pinning a moving tag in the backup.
        digest = pinned.split("@", 1)[1]
        image = "postgres:17-alpine@" + digest
        password = uuid.uuid4().hex
        configuration = {
            "services": {
                "db": {
                    "image": image,
                    "environment": {"POSTGRES_USER": "app", "POSTGRES_PASSWORD": password, "POSTGRES_DB": "app"},
                    "volumes": ["dbdata:/var/lib/postgresql/data"],
                    "healthcheck": {"test": ["CMD-SHELL", "pg_isready -U app -d app"], "interval": "1s", "timeout": "3s", "retries": 60},
                },
                "web": {
                    "image": image,
                    "entrypoint": ["sh", "-c", "while :; do sleep 10; done"],
                    "environment": {"PGPASSWORD": password},
                    "volumes": ["documents:/documents"],
                    "depends_on": {"db": {"condition": "service_healthy"}},
                },
            },
            "volumes": {"dbdata": {}, "documents": {}},
        }
        # Secrets here are disposable, randomly generated CI-only credentials.
        (repo / "compose.yaml").write_text(json.dumps(configuration))
        run("git", "-C", str(repo), "init", "-q")
        run("git", "-C", str(repo), "add", "compose.yaml")
        run("git", "-C", str(repo), "-c", "user.name=Recovery CI", "-c", "user.email=ci@example.invalid", "commit", "-qm", "disposable recovery fixture")
        run("restic", "init", env=env)

        marker = uuid.uuid4().hex
        check = json.dumps(["sh", "-ec",
            f'test "$(psql -XAt -h db -U app -d app -c "SELECT body FROM documents WHERE id=1")" = "{marker}"; '
            f'test "$(cat /documents/upload.txt)" = "{marker}"'])
        bad_check = json.dumps(["sh", "-ec", "exit 9"])

        try:
            host(original, "git-deploy", "--repo", str(repo), "--file", "compose.yaml", "--no-harden", "--no-snapshot")
            compose(original, "exec", "-T", "db", "psql", "-U", "app", "-d", "app", "-v", "ON_ERROR_STOP=1",
                    "-c", f"CREATE TABLE documents(id int PRIMARY KEY, body text NOT NULL); INSERT INTO documents VALUES (1, '{marker}');")
            compose(original, "exec", "-T", "web", "sh", "-ec", f"printf %s '{marker}' > /documents/upload.txt")
            # Baseline checks data, not merely container health or matching row counts.
            compose(original, "exec", "-T", "web", *json.loads(check))
            result = json.loads(host(original, "rehearse", "--database", "db", "--allow-downtime",
                                     "--verify-service", "web", "--verify-argv", check))
            snapshot = result["snapshot"]
            assert result["rehearsal"]["verification"] == "passed", result
            drill = result["rehearsal"]["project"]
            for kind in ("container", "network", "volume"):
                assert not resources(drill, kind), f"Rehearsal left {kind} resources"
            compose(original, "exec", "-T", "web", *json.loads(check))
            # Remove the original test deployment, including its test data.
            cleanup(original)
            for kind in ("container", "network", "volume"):
                assert not resources(original, kind), f"Original {kind} still exists"

            restored = json.loads(host(recovered, "restore", "--snapshot", snapshot,
                                       "--verify-service", "web", "--verify-argv", check))
            assert restored["verification"] == "passed", restored
            containers = resources(recovered, "container")
            assert len(containers) == 2, containers
            for container in json.loads(output("docker", "inspect", *containers)):
                assert not any((container["HostConfig"].get("PortBindings") or {}).values()), "Restore published a port"
            failure = subprocess.run(cli(failed, "restore", "--snapshot", snapshot,
                                         "--verify-service", "web", "--verify-argv", bad_check), env=env, text=True, capture_output=True)
            assert failure.returncode != 0 and "Application verification failed" in failure.stderr, failure.stderr
            denied = subprocess.run(cli(failed, "start"), env=env, text=True, capture_output=True)
            assert denied.returncode != 0 and "verified restore" in denied.stderr, denied.stderr
            print("Verified encrypted rehearsal, source removal, retained restore, exact SQL/file content, no published ports and failed-check rejection.")
        finally:
            for project in (failed, recovered, original):
                cleanup(project)


if __name__ == "__main__":
    main()
