# Coding Agent Integrations (MCP)

Fereld provides a standalone stdio Model Context Protocol server (`python -m fereld.mcp_server`) with zero `control_plane` imports.

## Safety Model
- **Default Read/Plan:** `fereld_cluster_status`, `fereld_list_templates`, and `fereld_plan_deploy` only inspect state or create a `PENDING` server-side `gate_id` bound to exact deployment arguments (`action_hash`).
- **Admin Approval Required:** An organization `admin` or `owner` resolves `POST /v1/agents/approvals/{gate_id}/resolve` to receive a single-use `approval_token`.
- **Execution:** `fereld_execute_deploy` submits `(approval_gate_id, approval_token)` to the control plane, which verifies the action hash, expiry, and single-use `CONSUMED` transition.

## Client Configuration (Claude Code, Cursor, Codex, Antigravity)
```json
{
  "mcpServers": {
    "fereld": {
      "command": "python",
      "args": ["-m", "fereld.mcp_server"],
      "env": {
        "FERELD_API_URL": "http://127.0.0.1:8080",
        "FERELD_API_KEY": "<scoped-member-or-readonly-key>"
      }
    }
  }
}
```
