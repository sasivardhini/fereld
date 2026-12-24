import json
import logging
import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv("FERELD_DATABASE_URL", "")

if DATABASE_URL.startswith("sqlite:////"):
    DB_PATH = Path("/" + DATABASE_URL[len("sqlite:////"):].lstrip("/"))
elif DATABASE_URL.startswith("sqlite:///"):
    DB_PATH = Path(DATABASE_URL[len("sqlite:///"):])
else:
    DB_PATH = Path(os.getenv("FERELD_DB_PATH", str(BASE_DIR / "fereld.db")))

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
INSECURE_DEFAULT_KEYS = {"dev-secret-key", "cluster-secret-token", "changeme", "secret", ""}
log = logging.getLogger("fereld.config")

DEV_SECRETS_FILE = Path(os.getenv("FERELD_DEV_SECRETS_FILE", Path.home() / ".fereld" / "dev-secrets.json"))


def is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in LOOPBACK_HOSTS


def _load_or_create_loopback_dev_secrets() -> tuple[str, str]:
    """Loads or generates high-entropy local dev credentials for loopback-only sessions."""
    try:
        if DEV_SECRETS_FILE.exists():
            data = json.loads(DEV_SECRETS_FILE.read_text(encoding="utf-8"))
            api_k = data.get("api_key", "")
            cls_t = data.get("cluster_token", "")
            if api_k and cls_t and api_k not in INSECURE_DEFAULT_KEYS and cls_t not in INSECURE_DEFAULT_KEYS:
                return api_k, cls_t
    except (OSError, ValueError, AttributeError) as exc:
        log.warning("Replacing unreadable local credentials in %s: %s", DEV_SECRETS_FILE, exc)

    api_k = f"fereld_dev_{secrets.token_urlsafe(24)}"
    cls_t = f"fereld_cluster_{secrets.token_urlsafe(24)}"
    try:
        DEV_SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Create the file private; a chmod after writing would leave a window where other users can read it.
        fd = os.open(DEV_SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.chmod(DEV_SECRETS_FILE, 0o600)
            json.dump({"api_key": api_k, "cluster_token": cls_t}, handle, indent=2)
    except OSError as exc:
        log.warning("Could not save local credentials to %s; new ones will be generated on restart: %s", DEV_SECRETS_FILE, exc)
    return api_k, cls_t


def _resolve_initial_credentials() -> tuple[str, str]:
    env_api = os.getenv("FERELD_API_KEY", "").strip()
    env_cluster = os.getenv("FERELD_CLUSTER_TOKEN", "").strip()
    host = os.getenv("FERELD_HOST", "127.0.0.1").strip()
    if env_api and env_cluster:
        return env_api, env_cluster
    if is_loopback_host(host):
        dev_api, dev_cluster = _load_or_create_loopback_dev_secrets()
        return env_api or dev_api, env_cluster or dev_cluster
    return env_api, env_cluster


HOST = os.getenv("FERELD_HOST", "127.0.0.1")
PORT = int(os.getenv("FERELD_PORT", "8080"))
ADMIN_API_KEY, CLUSTER_TOKEN = _resolve_initial_credentials()
STRIPE_WEBHOOK_SECRET = os.getenv("FERELD_STRIPE_WEBHOOK_SECRET", "")


def database_backend() -> str:
    if not DATABASE_URL or DATABASE_URL.startswith("sqlite:///"):
        return "sqlite"
    if DATABASE_URL.startswith(("postgresql://", "postgres://")):
        return "postgresql"
    raise RuntimeError("Unsupported FERELD_DATABASE_URL: use SQLite or PostgreSQL.")


def validate_startup_credentials(host: str = HOST) -> None:
    """Reject unsupported persistence configuration and unsafe remote credentials."""
    database_backend()
    if is_loopback_host(host):
        if not ADMIN_API_KEY or not CLUSTER_TOKEN:
            raise RuntimeError("Control plane credentials could not be initialized.")
        return
    env_api = os.getenv("FERELD_API_KEY", "").strip()
    env_cluster = os.getenv("FERELD_CLUSTER_TOKEN", "").strip()
    if env_api in INSECURE_DEFAULT_KEYS or env_cluster in INSECURE_DEFAULT_KEYS:
        raise RuntimeError(
            f"Refusing to bind non-loopback host '{host}' without explicit non-default "
            "FERELD_API_KEY and FERELD_CLUSTER_TOKEN environment variables."
        )
