"""Existing Docker Compose discovery, compatibility scanner, and recovery evidence report generator."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

COMPOSE_FILENAMES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")

_DB_TOKENS = ("postgres", "pgvector", "mysql", "mariadb", "mongo", "redis", "valkey", "qdrant", "chroma")
_AI_APP_TOKENS = ("open-webui", "ollama", "vllm", "sglang", "n8n", "dify", "flowise", "langflow")


def _resolve_compose_file(target: str | Path) -> Path:
    p = Path(target).expanduser().resolve()
    if p.is_file():
        return p
    if p.is_dir():
        for name in COMPOSE_FILENAMES:
            cand = p / name
            if cand.is_file():
                return cand
        raise FileNotFoundError(f"No Docker Compose file ({', '.join(COMPOSE_FILENAMES)}) found in {p}")
    raise FileNotFoundError(f"Compose path not found: {p}")


def _classify_image(name: str, image: str) -> str:
    hay = f"{name} {image}".lower()
    for tok in _DB_TOKENS:
        if tok in hay:
            return f"db:{tok}"
    for tok in _AI_APP_TOKENS:
        if tok in hay:
            return f"ai_app:{tok}"
    return "app"


def scan_compose_project(target: str | Path = ".") -> Dict[str, Any]:
    """Scan an existing Docker Compose project for Fereld recovery compatibility."""
    compose_path = _resolve_compose_file(target)
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict) or not data["services"]:
        raise ValueError(f"Compose file {compose_path} must define a non-empty 'services' mapping")

    top_volumes = sorted((data.get("volumes") or {}).keys()) if isinstance(data.get("volumes"), dict) else []
    services_out: List[Dict[str, Any]] = []
    databases: List[str] = []
    ai_services: List[str] = []
    bind_mounts: List[Dict[str, str]] = []
    warnings: List[str] = []
    recommended_checks: List[str] = []

    for sname, svc in sorted(data["services"].items()):
        if not isinstance(svc, dict):
            continue
        image = str(svc.get("image") or "")
        kind = _classify_image(sname, image)
        if kind.startswith("db:"):
            databases.append(sname)
            if "postgres" in kind or "pgvector" in kind:
                recommended_checks.append(f"{sname}: verify pg_dump/pg_restore row counts across all user tables")
            elif "qdrant" in kind or "chroma" in kind:
                recommended_checks.append(f"{sname}: verify vector collection count and non-empty embeddings")
        elif kind.startswith("ai_app:"):
            ai_services.append(sname)
            if "ollama" in kind:
                recommended_checks.append(f"{sname}: verify /api/tags returns expected local model weights")
            elif "open-webui" in kind:
                recommended_checks.append(f"{sname}: verify HTTP /health and authenticated chat/citation retrieval")
            elif "n8n" in kind:
                recommended_checks.append(f"{sname}: verify workflow credentials and webhook endpoint after restore")

        if image and (":" not in image.split("/")[-1] or image.endswith(":latest")):
            warnings.append(f"Service '{sname}' uses unpinned image '{image}'; pin a version tag or digest for deterministic restore.")
        if not svc.get("restart"):
            warnings.append(f"Service '{sname}' has no 'restart' policy configured (won't auto-recover on host reboot).")

        svc_vols = svc.get("volumes") or []
        for v in svc_vols:
            if isinstance(v, str):
                src = v.split(":", 1)[0]
                if src.startswith((".", "/", "~")):
                    bind_mounts.append({"service": sname, "source": src, "spec": v})
                    warnings.append(f"Service '{sname}' uses bind mount '{v}'; host bind mounts require explicit archive inclusion.")
            elif isinstance(v, dict) and v.get("type") == "bind":
                src = str(v.get("source") or "")
                bind_mounts.append({"service": sname, "source": src, "spec": src})
                warnings.append(f"Service '{sname}' uses bind mount '{src}'; host bind mounts require explicit archive inclusion.")

        services_out.append({
            "name": sname,
            "image": image,
            "kind": kind,
            "restart": svc.get("restart") or None,
        })

    if not databases:
        warnings.append("No database service detected; verify whether stateful data lives in an external DB.")

    status = "READY" if not warnings else "READY_WITH_WARNINGS"
    return {
        "status": status,
        "compose_file": str(compose_path),
        "services": services_out,
        "databases": databases,
        "ai_services": ai_services,
        "named_volumes": top_volumes,
        "bind_mounts": bind_mounts,
        "warnings": warnings,
        "recommended_checks": recommended_checks,
    }


def render_recovery_report(
    scan_result: Dict[str, Any],
    rehearsal_result: Optional[Dict[str, Any]] = None,
    *,
    fmt: str = "markdown",
) -> str:
    """Render a customer-ready recovery readiness & evidence report (Markdown or JSON)."""
    report_obj = {
        "status": scan_result.get("status", "UNKNOWN"),
        "compose_file": scan_result.get("compose_file"),
        "databases": scan_result.get("databases", []),
        "ai_services": scan_result.get("ai_services", []),
        "named_volumes": scan_result.get("named_volumes", []),
        "warnings": scan_result.get("warnings", []),
        "recommended_checks": scan_result.get("recommended_checks", []),
        "rehearsal": rehearsal_result,
    }
    if fmt == "json":
        return json.dumps(report_obj, indent=2)

    lines = [
        "# Fereld Recovery Readiness & Evidence Report",
        "",
        f"- **Status:** `{report_obj['status']}`",
        f"- **Compose File:** `{report_obj['compose_file']}`",
        f"- **Databases:** {', '.join(report_obj['databases']) or 'none detected'}",
        f"- **AI / App Templates:** {', '.join(report_obj['ai_services']) or 'none detected'}",
        f"- **Named Volumes:** {', '.join(report_obj['named_volumes']) or 'none'}",
        "",
    ]
    if rehearsal_result:
        lines.extend([
            "## Latest Restore Rehearsal",
            f"- **Verification:** `{rehearsal_result.get('verification', 'unknown')}`",
            f"- **Duration (RTO):** `{rehearsal_result.get('duration_seconds', '?')}s`",
            "",
        ])
    if report_obj["warnings"]:
        lines.append("## Compatibility Warnings")
        lines.extend(f"- {w}" for w in report_obj["warnings"])
        lines.append("")
    if report_obj["recommended_checks"]:
        lines.append("## Recommended Post-Restore Checks")
        lines.extend(f"- {c}" for c in report_obj["recommended_checks"])
        lines.append("")
    return "\n".join(lines)
