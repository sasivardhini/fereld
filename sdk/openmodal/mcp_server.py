"""OpenModal Model Context Protocol (MCP) stdio server for coding agents.

Allows Claude Code, Cursor, Codex, and Antigravity to inspect cluster capacity,
list AI infrastructure templates, generate dry-run deployment plans, and execute
approved deployments over scoped API keys.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional


MCP_PROTOCOL_VERSION = "2024-11-05"

TOOLS: List[Dict[str, Any]] = [
    {
        "name": "openmodal_cluster_status",
        "description": "Inspect connected CPU/GPU workers, active tasks, and inference engines on your OpenModal cluster.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "openmodal_list_templates",
        "description": "List pinned AI and database service templates (Ollama, vLLM, Open WebUI, Qdrant, Postgres, n8n, Langfuse, etc.).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "openmodal_plan_deploy",
        "description": "Generate a non-destructive dry-run deployment plan before requesting human approval.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string"},
                "image_tag": {"type": "string"},
                "template": {"type": "string"},
                "gpu_type": {"type": "string"},
            },
            "required": ["app_name"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_execute_deploy",
        "description": "Execute a deployment on OpenModal. Requires explicit human approval (`approved=true`) when approval policy is enabled.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "image_tag": {"type": "string"},
                "approved": {"type": "boolean"},
            },
            "required": ["app_id", "image_tag", "approved"],
            "additionalProperties": False,
        },
    },
]


def _api_request(method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = os.getenv("OPENMODAL_API_URL", "http://127.0.0.1:8080").rstrip("/")
    token = os.getenv("OPENMODAL_API_KEY", "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=15.0) as resp:
            return json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:512]
        raise RuntimeError(f"OpenModal API HTTP {exc.code}: {detail}") from exc


def handle_tool_call(name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    if name == "openmodal_cluster_status":
        status = _api_request("GET", "/status")
        engines = _api_request("GET", "/v1/inference/engines")
        return {"status": status, "inference_engines": engines.get("engines", {})}

    if name == "openmodal_list_templates":
        from control_plane.hosting import SERVICE_TEMPLATES

        return {"templates": SERVICE_TEMPLATES}

    if name == "openmodal_plan_deploy":
        app_name = str(arguments["app_name"]).strip()
        if not app_name:
            raise ValueError("app_name must not be empty")
        return {
            "dry_run": True,
            "requires_human_approval": True,
            "plan": {
                "app_name": app_name,
                "image_tag": arguments.get("image_tag") or "auto-build",
                "template": arguments.get("template"),
                "gpu_type": arguments.get("gpu_type"),
                "next_step": "Confirm plan with user and call openmodal_execute_deploy with approved=true.",
            },
        }

    if name == "openmodal_execute_deploy":
        require_approval = os.getenv("OPENMODAL_MCP_REQUIRE_APPROVAL", "1").strip() != "0"
        if require_approval and not arguments.get("approved"):
            raise PermissionError("Deployment blocked: explicit human approval (approved=true) is required.")
        return _api_request(
            "POST",
            f"/v1/hosting/apps/{arguments['app_id']}/deploy",
            {
                "commit_sha": arguments.get("commit_sha") or "HEAD",
                "image_tag": arguments["image_tag"],
            },
        )

    raise ValueError(f"Unknown MCP tool: {name}")


def handle_jsonrpc_message(msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    try:
        if method == "initialize":
            result = {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "openmodal-mcp", "version": "0.1.0"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            tool_name = str(params.get("name") or "")
            tool_args = params.get("arguments") or {}
            payload = handle_tool_call(tool_name, tool_args)
            result = {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}]}
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}


def main() -> None:
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        resp = handle_jsonrpc_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
