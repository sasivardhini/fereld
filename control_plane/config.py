import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv("OPENMODAL_DATABASE_URL", "")

if DATABASE_URL.startswith("sqlite:////"):
    DB_PATH = Path("/" + DATABASE_URL[len("sqlite:////"):].lstrip("/"))
elif DATABASE_URL.startswith("sqlite:///"):
    DB_PATH = Path(DATABASE_URL[len("sqlite:///"):])
else:
    DB_PATH = Path(os.getenv("OPENMODAL_DB_PATH", str(BASE_DIR / "openmodal.db")))

ADMIN_API_KEY = os.getenv("OPENMODAL_API_KEY", "dev-secret-key")
CLUSTER_TOKEN = os.getenv("OPENMODAL_CLUSTER_TOKEN", "cluster-secret-token")
STRIPE_WEBHOOK_SECRET = os.getenv("OPENMODAL_STRIPE_WEBHOOK_SECRET", "")
