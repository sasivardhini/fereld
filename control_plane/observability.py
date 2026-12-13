"""
Phase 11 — Observability, Structured JSON Logging, Correlation IDs, and Redacted Diagnostic Bundles.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict

from .db_backend import get_pool_stats
from .ha_coordinator import HACoordinator
from .migrations import get_schema_status

SENSITIVE_KEYS = {
    "token",
    "api_key",
    "password",
    "secret",
    "authorization",
    "cluster_token",
    "worker_credential",
    "enrollment_token",
    "connection_uri_enc",
    "variables_enc",
    "env_vars_json",
    "key_pem",
}


def redact_secrets(obj: Any) -> Any:
    """Recursively redacts sensitive credentials and secrets from diagnostic payloads."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in SENSITIVE_KEYS or any(s in kl for s in ("secret", "password", "token", "credential", "private_key")):
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_secrets(v)
        return out
    if isinstance(obj, list):
        return [redact_secrets(i) for i in obj]
    return obj


def json_log_record(level: str, event: str, correlation_id: str = "", **fields: Any) -> str:
    record = {
        "ts": time.time(),
        "level": level.upper(),
        "event": event,
        "correlation_id": correlation_id,
        **redact_secrets(fields),
    }
    return json.dumps(record, default=str)


def export_diagnostic_bundle() -> Dict[str, Any]:
    """Builds a secret-redacted diagnostic bundle for incident triage."""
    bundle = {
        "generated_at": time.time(),
        "schema": get_schema_status(),
        "db_pool": get_pool_stats(),
        "ha_lease": HACoordinator.get_lease_status("scheduler_leader"),
        "node_id": HACoordinator.get_node_id(),
        "draining": HACoordinator.is_draining(),
    }
    return redact_secrets(bundle)
