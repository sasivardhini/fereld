"""Logging setup, secret redaction and the diagnostic bundle."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from typing import Any, Dict, Optional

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


class JsonLogFormatter(logging.Formatter):
    """One JSON object per line; extra fields passed as `extra={"fields": {...}}` are redacted."""

    def format(self, record: logging.LogRecord) -> str:
        fields = dict(getattr(record, "fields", None) or {})
        if record.exc_info:
            fields["exception"] = self.formatException(record.exc_info)
        return json_log_record(record.levelname, record.getMessage(), logger=record.name, **fields)


_URL_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|api_key|apikey|access_token|key|auth|password|secret|credential)=)[^&\s\"']+"
)


def redact_url_secrets(text: str) -> str:
    """Replaces credential values in URL query strings with [REDACTED]."""
    return _URL_SECRET_RE.sub(r"\1[REDACTED]", text)


class UrlSecretRedactionFilter(logging.Filter):
    """Redacts ?token=... style credentials from uvicorn access and handshake log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(redact_url_secrets(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: redact_url_secrets(v) if isinstance(v, str) else v for k, v in record.args.items()}
        if isinstance(record.msg, str):
            record.msg = redact_url_secrets(record.msg)
        return True


def install_access_log_redaction() -> None:
    redactor = UrlSecretRedactionFilter()
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn"):
        lg = logging.getLogger(name)
        if not any(isinstance(f, UrlSecretRedactionFilter) for f in lg.filters):
            lg.addFilter(redactor)


def configure_logging() -> None:
    """Configures the `fereld` loggers. FERELD_LOG_LEVEL sets the level, FERELD_LOG_FORMAT=json switches to JSON lines."""
    handler = logging.StreamHandler()
    if os.getenv("FERELD_LOG_FORMAT", "text").strip().lower() == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("fereld")
    root.handlers = [handler]
    root.setLevel(os.getenv("FERELD_LOG_LEVEL", "INFO").strip().upper() or "INFO")
    root.propagate = False
    install_access_log_redaction()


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


def send_alertmanager_alert(
    webhook_url: str,
    alertname: str,
    severity: str,
    summary: str,
    labels: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Delivers an Alertmanager-compatible alert payload over HTTP POST."""
    payload = [
        {
            "labels": {"alertname": alertname, "severity": severity, **redact_secrets(labels or {})},
            "annotations": {"summary": summary},
            "startsAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
    ]
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return {"status_code": resp.status, "delivered": 200 <= resp.status < 300}


def export_otlp_span(
    endpoint_url: str,
    trace_id: str,
    span_name: str,
    attributes: Optional[Dict[str, Any]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Exports an OTLP/HTTP JSON span payload to an OpenTelemetry collector endpoint."""
    now_ns = int(time.time() * 1_000_000_000)
    safe_attrs = [
        {"key": str(k), "value": {"stringValue": str(v)}}
        for k, v in redact_secrets(attributes or {}).items()
    ]
    payload = {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "fereld-control-plane"}}]},
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": trace_id,
                                "spanId": trace_id[:16],
                                "name": span_name,
                                "startTimeUnixNano": str(now_ns),
                                "endTimeUnixNano": str(now_ns + 1_000_000),
                                "attributes": safe_attrs,
                            }
                        ]
                    }
                ],
            }
        ]
    }
    req = urllib.request.Request(
        endpoint_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return {"status_code": resp.status, "exported": 200 <= resp.status < 300}
