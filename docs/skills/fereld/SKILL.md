---
name: fereld
description: Operate Fereld self-hosted AI infrastructure safely via MCP and CLI (inspect cluster capacity, plan deployments/rollbacks, and execute with server-side admin approval).
---

# Fereld Agent Skill

1. **Inspect Cluster & Diagnostics First:**
   - Run `python scripts/doctor.py --json` or `fereld status --json`, or call MCP tool `fereld_cluster_status`.
2. **Never Bypass Server-Side Approvals:**
   - Call `fereld_plan_deploy` or `fereld_plan_rollback` to create a `PENDING` `approval_gate_id` bound to exact arguments (`action_hash`).
   - Ask a human organization `admin` to approve `POST /v1/agents/approvals/{gate_id}/resolve` and supply the single-use `approval_token`.
   - Execute with `fereld_execute_deploy` or `fereld_execute_rollback`.
3. **Diagnose Failures:**
   - Call `fereld_diagnose_app` to inspect the latest deployment status and identify `recommended_rollback_target`.
