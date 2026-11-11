# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| 1.6.x   | :white_check_mark: |
| < 1.6   | :x:                |

## Reporting a Vulnerability

The OpenModal team takes security seriously. If you discover a vulnerability in OpenModal, please report it responsibly:

1. **Do not create a public GitHub issue.**
2. Send an email to `security@openmodal.dev` with:
   - A description of the vulnerability.
   - Steps or proof-of-concept to reproduce the issue.
   - The affected component (Control Plane, Worker Agent, or Python SDK).
3. You will receive an acknowledgment within 48 hours.
4. We will coordinate a fix and release a patched version before public disclosure.

## Security Architecture

OpenModal enforces several core security invariants:
- **Sandbox Isolation**: Containerized tasks run within isolated namespaces with unprivileged execution, ephemeral filesystems, and bounded resource limits (CPU/Memory).
- **Constant-Time Authentication**: Control plane token comparisons use `hmac.compare_digest` to prevent timing attacks.
- **Storage Safety**: Volume access and snapshot identifiers are validated to prevent directory traversal attacks (CWE-22).
