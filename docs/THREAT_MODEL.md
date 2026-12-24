# Fereld Threat Model

## Scope & Trust Boundaries
1. **Control Plane API & RBAC (`read_only`, `member`, `admin`, `owner`)**:
   - API keys are stored as SHA-256 digests (`api_keys.key_digest`), compared in constant time, and scoped to `org_id`.
   - Service accounts and agent identities should use `read_only` or `member` keys; `admin` keys are required to resolve human approval gates (`POST /v1/agents/approvals/{gate_id}/resolve`).
2. **Agent / MCP Authorization Boundary (`sdk/fereld/mcp_server.py`, `approval_gates`)**:
   - Caller-supplied approval flags are never trusted.
   - `fereld_plan_deploy` creates a server-side `gate_id` bound to `sha256(canonical_json(action_name, payload))` with an expiration timestamp (`expires_at`).
   - Only an `admin`/`owner` can resolve the gate to mint a single-use `approval_token` (stored hashed as `token_hash`).
   - `POST /v1/hosting/apps/{app_id}/deploy` atomically verifies `status == 'APPROVED'`, expiry, `action_hash`, and `token_hash` via `hmac.compare_digest`, then transitions the gate to `CONSUMED` to prevent replay or parameter tampering.
3. **Git & Secret Handling (`control_plane/hosting*.py`)**:
   - Private Git HTTPS tokens are delivered via ephemeral `0o700` `GIT_ASKPASS` scripts + `FERELD_GIT_ASKPASS_TOKEN` env var (never in `argv`), with stderr redaction.
   - Stored secrets and managed DB credentials are encrypted at rest with Fernet (`FERELD_SECRET_KEY`).
4. **Sandbox & Browser Egress Isolation (`control_plane/agent_platform.py`)**:
   - Browser sessions require `--internal` Docker networking + an explicit filtering proxy (`FERELD_BROWSER_PROXY_URL`) or `network_mode=none`, plus DNS SSRF/private-IP checks and `runsc` (gVisor) runtime verification.
5. **Provider and Inference Control**:
   - The Temporal and SkyPilot lifecycle APIs require platform root. Provider records are bound to an organization and kept outside the public Dict API.
   - Temporal callers select timer durations. Operators configure the server, namespace, and task queue, and workers register only deterministic timer workflows.
   - Fereld only signals Ollama and llama.cpp processes owned by the current process. Existing inference PIDs from persisted records carry no signaling authority.
6. **Known Preview Limitations**:
   - Fereld is currently a trusted-workload preview. Unverified multi-tenant hostile code execution requires external Firecracker/Kata hardware qualification and an independent security audit.

## Identity and audit operations

Both the explicit enterprise adapter and the API require a verified HS256 identity before applying role policy. The adapter requires an explicit secret. Configure issuer, audience and secret together for API sign-in. Use a dedicated issuer secret and rotate it on every replica together. The OpenBao client requires a direct endpoint and rejects redirects.

PostgreSQL audit writers serialize head selection and insertions inside one transaction. The global verification route checks continuity of the recorded chain. Its hash covers the previous hash, organization, actor ID, action, resource type and ID, status and timestamp. Preserve actor roles, source addresses and event details in an independently controlled archive. A successful chain check does not prove those fields or detect deletion of the tail.
