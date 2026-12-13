"""OpenModal Model Context Protocol (MCP) stdio server for coding agents.

Standalone SDK module (zero control_plane imports) allowing Claude Code, Cursor,
Codex, and Antigravity to inspect cluster capacity, list live API-backed AI
templates, request server-side action-bound deployment approvals, and execute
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
        "description": "List live API-backed AI and database service templates from the OpenModal control plane.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "openmodal_plan_deploy",
        "description": "Create a server-side, action-bound approval request (`gate_id`) for a deployment before requesting human admin authorization.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "image_tag": {"type": "string"},
                "image_digest": {"type": "string"},
                "branch": {"type": "string"},
                "is_preview": {"type": "boolean"},
                "pr_number": {"type": "integer"},
                "template": {"type": "string"},
                "gpu_type": {"type": "string"},
            },
            "required": ["app_id", "image_tag"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_execute_deploy",
        "description": "Execute a deployment using a server-issued, single-use, action-bound (`gate_id`, `approval_token`) granted by a human admin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "commit_sha": {"type": "string"},
                "image_tag": {"type": "string"},
                "image_digest": {"type": "string"},
                "branch": {"type": "string"},
                "is_preview": {"type": "boolean"},
                "pr_number": {"type": "integer"},
                "approval_gate_id": {"type": "string"},
                "approval_token": {"type": "string"},
            },
            "required": ["app_id", "image_tag", "approval_gate_id", "approval_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_plan_rollback",
        "description": "Create a server-side, action-bound approval request (`gate_id`) to roll back an application to a previous verified deployment.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "target_deployment_id": {"type": "string"},
            },
            "required": ["app_id", "target_deployment_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_execute_rollback",
        "description": "Execute an application rollback using a server-issued, single-use, action-bound (`approval_gate_id`, `approval_token`).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "target_deployment_id": {"type": "string"},
                "approval_gate_id": {"type": "string"},
                "approval_token": {"type": "string"},
            },
            "required": ["app_id", "target_deployment_id", "approval_gate_id", "approval_token"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_inference_chat",
        "description": "Send a chat completion request through OpenModal's OpenAI-compatible inference gateway.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "engine": {"type": "string"},
                "model": {"type": "string"},
                "messages": {"type": "array"},
            },
            "required": ["model", "messages"],
            "additionalProperties": False,
        },
    },
    {
        "name": "openmodal_diagnose_app",
        "description": "Inspect recent deployments, failure statuses, and cluster worker availability for an app to diagnose issues and recommend rollback targets.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
            },
            "required": ["app_id"],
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
        return _api_request("GET", "/v1/hosting/templates")

    if name == "openmodal_plan_deploy":
        app_id = str(arguments["app_id"]).strip()
        image_tag = str(arguments["image_tag"]).strip()
        commit_sha = str(arguments.get("commit_sha") or "HEAD").strip()
        if not app_id or not image_tag:
            raise ValueError("app_id and image_tag must not be empty")
        action_payload = {
            "app_id": app_id,
            "commit_sha": commit_sha,
            "image_tag": image_tag,
            "image_digest": arguments.get("image_digest"),
            "branch": str(arguments.get("branch") or "main"),
            "is_preview": bool(arguments.get("is_preview", False)),
            "pr_number": arguments.get("pr_number"),
        }
        gate = _api_request(
            "POST",
            "/v1/agents/approvals",
            {"action_name": "hosting.deploy", "payload": action_payload},
        )
        return {
            "dry_run": True,
            "requires_human_approval": True,
            "approval_gate_id": gate["gate_id"],
            "action_hash": gate.get("action_hash"),
            "expires_at": gate.get("expires_at"),
            "plan": {
                **action_payload,
                "template": arguments.get("template"),
                "gpu_type": arguments.get("gpu_type"),
                "next_step": f"Ask an org admin to approve gate '{gate['gate_id']}' via POST /v1/agents/approvals/{gate['gate_id']}/resolve, then call openmodal_execute_deploy with the issued approval_token.",
            },
        }

    if name == "openmodal_execute_deploy":
        gate_id = str(arguments.get("approval_gate_id") or "").strip()
        approval_token = str(arguments.get("approval_token") or "").strip()
        if not gate_id or not approval_token:
            raise PermissionError("Server-issued approval_gate_id and approval_token are required.")
        return _api_request(
            "POST",
            f"/v1/hosting/apps/{arguments['app_id']}/deploy",
            {
                "commit_sha": str(arguments.get("commit_sha") or "HEAD").strip(),
                "image_tag": str(arguments["image_tag"]).strip(),
                "image_digest": arguments.get("image_digest"),
                "branch": str(arguments.get("branch") or "main"),
                "is_preview": bool(arguments.get("is_preview", False)),
                "pr_number": arguments.get("pr_number"),
                "approval_gate_id": gate_id,
                "approval_token": approval_token,
            },
        )

    if name == "openmodal_plan_rollback":
        app_id = str(arguments["app_id"]).strip()
        target_dep_id = str(arguments["target_deployment_id"]).strip()
        if not app_id or not target_dep_id:
            raise ValueError("app_id and target_deployment_id must not be empty")
        action_payload = {"app_id": app_id, "target_deployment_id": target_dep_id}
        gate = _api_request(
            "POST",
            "/v1/agents/approvals",
            {"action_name": "hosting.rollback", "payload": action_payload},
        )
        return {
            "dry_run": True,
            "requires_human_approval": True,
            "approval_gate_id": gate["gate_id"],
            "action_hash": gate.get("action_hash"),
            "expires_at": gate.get("expires_at"),
            "plan": action_payload,
        }

    if name == "openmodal_execute_rollback":
        gate_id = str(arguments.get("approval_gate_id") or "").strip()
        approval_token = str(arguments.get("approval_token") or "").strip()
        if not gate_id or not approval_token:
            raise PermissionError("Server-issued approval_gate_id and approval_token are required.")
        return _api_request(
            "POST",
            f"/v1/hosting/apps/{arguments['app_id']}/rollback",
            {
                "target_deployment_id": str(arguments["target_deployment_id"]).strip(),
                "approval_gate_id": gate_id,
                "approval_token": approval_token,
            },
        )

    if name == "openmodal_inference_chat":
        return _api_request(
            "POST",
            "/v1/inference/chat/completions",
            {
                "engine": str(arguments.get("engine") or "vllm").strip(),
                "model": str(arguments["model"]).strip(),
                "messages": list(arguments["messages"]),
            },
        )

    if name == "openmodal_diagnose_app":
        app_id = str(arguments["app_id"]).strip()
        if not app_id:
            raise ValueError("app_id must not be empty")
        deps = _api_request("GET", f"/v1/hosting/apps/{app_id}/deployments").get("deployments", [])
        status = _api_request("GET", "/status")
        latest = deps[0] if deps else None
        last_good = next((d for d in deps if d.get("status") in ("ACTIVE", "SUPERSEDED")), None)
        return {
            "app_id": app_id,
            "latest_deployment": latest,
            "recommended_rollback_target": last_good.get("deployment_id") if last_good else None,
            "active_workers": status.get("total_workers", 0),
            "diagnosis": (
                f"Latest deployment is {latest.get('status')}" if latest else "No deployments recorded yet"
            ),
        }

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
                "serverInfo": {"name": "openmodal-mcp", "version": "0.2.0"},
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
