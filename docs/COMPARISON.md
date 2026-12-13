# OpenModal Competitive Comparison

OpenModal focuses on combining application hosting, Python CPU/GPU compute, model serving, and agent sandboxes on hardware you own.

| Capability | OpenModal (Preview) | Coolify | Modal | Northflank |
| --- | --- | --- | --- | --- |
| Self-hosted / BYOC ownership | Yes (Apache-2.0) | Yes (Apache-2.0) | Managed SaaS | Managed + BYOC |
| App hosting + managed DBs | Yes (Docker + Caddy + Postgres/Redis/Qdrant) | Mature (360+ templates) | Web endpoints only | Yes |
| Python `@app.function` & DAGs | Yes (native SDK) | No | Mature | Container jobs |
| Agent-native MCP + server-side approvals | Yes (`openmodal-mcp` + `approval_gates`) | MCP server | Sandboxes | API/CLI |
| Production maturity | Preview (local verification; external gates pending) | Mature | Mature | Mature |

For detailed limitations, see [LIMITATIONS.md](LIMITATIONS.md).
