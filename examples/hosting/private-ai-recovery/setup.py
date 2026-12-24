#!/usr/bin/env python3
"""Deploy and seed the reference private AI app, or print its recovery check.

  python3 setup.py env   ENV_FILE                  # create secrets (once, outside Git)
  python3 setup.py seed  PROJECT ENV_FILE          # after `fereld host git-deploy`
  python3 setup.py check PROJECT                   # run the recovery check on a project
  python3 setup.py argv                            # JSON argv for --verify-argv

Standard library only. Needs Docker and internet access during `seed` to pull
the two Ollama models into the project's `models` volume.
"""
import base64
import hashlib
import hmac
import json
import secrets
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHAT_MODEL = "qwen2.5:0.5b"
EMBED_MODEL = "nomic-embed-text"


def _b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _jwt(secret, sub):
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = _b64(json.dumps({"role": "postgres", "sub": sub}).encode())
    signature = hmac.new(secret.encode(), f"{header}.{body}".encode(), hashlib.sha256).digest()
    return f"{header}.{body}.{_b64(signature)}"


def _read_env(path):
    values = {}
    for line in Path(path).read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            values[key] = value
    return values


def _write_env(path, values):
    path = Path(path)
    path.touch(mode=0o600, exist_ok=True)
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()))


def _container(project, service):
    ids = subprocess.run(
        ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={project}",
         "--filter", f"label=com.docker.compose.service={service}"],
        check=True, capture_output=True, text=True).stdout.split()
    if len(ids) != 1:
        sys.exit(f"Expected one running {service} container in project {project}, found {len(ids)}")
    return ids[0]


def _exec(project, service, *argv, data=None, user=None):
    options = ["--user", user] if user else []
    return subprocess.run(["docker", "exec", "-i", *options, _container(project, service), *argv],
                          input=data, check=True, capture_output=True, text=True).stdout


def _psql(project, sql):
    return _exec(project, "db", "psql", "-v", "ON_ERROR_STOP=1", "-qAt", "-U", "postgres", "-d", "app", data=sql)


def _embed(project, text):
    reply = _exec(project, "checker", "curl", "-sSf", "http://model:11434/api/embed",
                  "-d", json.dumps({"model": EMBED_MODEL, "input": text}))
    return json.loads(reply)["embeddings"][0]


def cmd_env(path):
    if Path(path).exists():
        sys.exit(f"{path} exists; keep using it so the backup and the restore share the same secrets")
    secret = secrets.token_urlsafe(48)
    code = "FX-" + secrets.token_hex(5).upper()
    _write_env(path, {
        "POSTGRES_PASSWORD": secrets.token_urlsafe(24),
        "JWT_SECRET": secret,
        "ALICE_TOKEN": _jwt(secret, "alice"),
        "BOB_TOKEN": _jwt(secret, "bob"),
        "EXPECTED_CODE": code,
        "EXPECTED_UPLOAD_SHA256": "pending-seed",
        "EXPECTED_MODEL_DIGEST": "pending-seed",
    })
    print(f"Wrote {path}. Export it before deploying: set -a; . {path}; set +a")


def cmd_seed(project, env_path):
    env = _read_env(env_path)
    code = env["EXPECTED_CODE"]
    for model in (CHAT_MODEL, EMBED_MODEL):
        print(f"Pulling {model} into the project's models volume...")
        _exec(project, "model", "ollama", "pull", model)
    tags = json.loads(_exec(project, "checker", "curl", "-sSf", "http://model:11434/api/tags"))
    digest = next(m["digest"] for m in tags["models"] if m["name"] == CHAT_MODEL)

    handbook = (f"Operations handbook. Section 4.2 Dispatch. The warehouse dispatch reference is {code}. "
                "Quote it on every outbound pallet manifest.\n")
    playbook = "Sales playbook. Section 1. Offer annual billing first and confirm the renewal date in writing.\n"
    _exec(project, "checker", "sh", "-c", "cat > /uploads/handbook.txt", data=handbook, user="0")
    _exec(project, "checker", "sh", "-c", "cat > /uploads/playbook.txt", data=playbook, user="0")
    upload_sha = hashlib.sha256(handbook.encode()).hexdigest()

    _psql(project, (HERE / "schema.sql").read_text())
    rows = [("Operations handbook", "Operations handbook, section 4.2", "operations", handbook, "handbook.txt"),
            ("Sales playbook", "Sales playbook, section 1", "sales", playbook, "playbook.txt")]
    statements = ["insert into app.members values ('alice', 'operations'), ('bob', 'sales');"]
    for title, citation, group, body, path in rows:
        vector = "{" + ",".join(repr(float(x)) for x in _embed(project, body)) + "}"
        statements.append(
            "insert into app.documents (title, citation, group_name, body, file_path, file_sha256, embedding, embedding_model) "
            f"values ('{title}', '{citation}', '{group}', $body${body.strip()}$body$, '{path}', "
            f"'{hashlib.sha256(body.encode()).hexdigest()}', '{vector}', '{EMBED_MODEL}');")
    statements.append("notify pgrst, 'reload schema';")
    _psql(project, "\n".join(statements))

    env["EXPECTED_PLAYBOOK_SHA256"] = hashlib.sha256(playbook.encode()).hexdigest()
    env["EXPECTED_UPLOAD_SHA256"] = upload_sha
    env["EXPECTED_MODEL_DIGEST"] = digest
    _write_env(env_path, env)
    print(f"Seeded. Updated {env_path} with the upload hash and model digest.")
    print("Re-export the file and run `fereld host git-deploy` again so the checker receives them.")


def cmd_argv():
    print(json.dumps(["sh", "-ec", (HERE / "check.sh").read_text()]))


def cmd_check(project):
    container = _container(project, "checker")
    result = subprocess.run(["docker", "exec", container, "sh", "-ec", (HERE / "check.sh").read_text()])
    sys.exit(result.returncode)


if __name__ == "__main__":
    commands = {"env": (cmd_env, 1), "seed": (cmd_seed, 2), "argv": (cmd_argv, 0), "check": (cmd_check, 1)}
    if len(sys.argv) < 2 or sys.argv[1] not in commands or len(sys.argv) - 2 != commands[sys.argv[1]][1]:
        sys.exit(__doc__)
    commands[sys.argv[1]][0](*sys.argv[2:])
