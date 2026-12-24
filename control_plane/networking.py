"""Gateway configuration, ACME challenges and service discovery."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional

from .db_backend import get_db


_SITE_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_HEALTH_PATH_RE = re.compile(r"/[A-Za-z0-9._~/?&=%+-]*")


def validate_route(domain: Any, health_uri: Any) -> None:
    """These values are written into a gateway config shared by every app, so they may not carry any syntax."""
    if not isinstance(domain, str) or len(domain) > 253 or not _SITE_RE.fullmatch(domain):
        raise ValueError("Domain may contain only letters, digits, dots, hyphens and underscores")
    if not isinstance(health_uri, str) or not _HEALTH_PATH_RE.fullmatch(health_uri):
        raise ValueError("Health check path must start with '/' and contain no spaces or special characters")


def generate_caddyfile(routes: List[Dict[str, Any]], acme_email: str = "admin@fereld.local") -> str:
    """Generates a production Caddyfile with automatic HTTPS, HTTP->HTTPS redirects, and SSE/WS streaming."""
    lines = [
        "{",
        f"    email {acme_email}",
        "}",
        "",
    ]
    for r in routes:
        domain = r["domain"]
        upstreams = r.get("upstreams") or [u.strip() for u in str(r["upstream"]).split(",") if u.strip()]
        upstream_str = " ".join(upstreams)
        health_uri = r.get("health_uri", "/health")
        validate_route(domain, health_uri)
        lines.extend([
            f"{domain} {{",
            "    encode gzip",
            f"    reverse_proxy {upstream_str} {{",
            "        flush_interval -1",
            f"        health_uri {health_uri}",
            "        health_interval 10s",
            "        lb_policy least_conn",
            "    }",
            "}",
            "",
        ])
    return "\n".join(lines)


def generate_traefik_dynamic_config(routes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Generates a Traefik v3 dynamic HTTP router/service configuration with TLS & health checks."""
    routers: Dict[str, Any] = {}
    services: Dict[str, Any] = {}
    for idx, r in enumerate(routes):
        key = f"app-{idx}"
        routers[key] = {
            "rule": f"Host(`{r['domain']}`)",
            "entryPoints": ["websecure"],
            "service": key,
            "tls": {"certResolver": "letsencrypt"},
        }
        upstreams = r.get("upstreams") or [u.strip() for u in str(r["upstream"]).split(",") if u.strip()]
        services[key] = {
            "loadBalancer": {
                "servers": [{"url": f"http://{u}"} for u in upstreams],
                "healthCheck": {"path": r.get("health_uri", "/health"), "interval": "10s"},
            }
        }
    return {"http": {"routers": routers, "services": services}}


def compute_domain_verification_token(org_id: str, domain: str) -> str:
    """Deterministic DNS TXT verification record value for domain ownership validation."""
    digest = hashlib.sha256(f"fereld-verify:{org_id}:{domain.lower().strip()}".encode("utf-8")).hexdigest()[:32]
    return f"fereld-domain-verification={digest}"


def resolve_internal_service(org_id: str, service_name: str) -> Optional[Dict[str, Any]]:
    """
    Resolves a private internal service strictly within the caller's organization,
    enforcing per-tenant network isolation.
    """
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT service_id, org_id, name, template_type, internal_host, port, status FROM managed_services WHERE org_id = ? AND name = ? LIMIT 1",
            (org_id, service_name),
        )
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        cur.close()
        conn.close()
