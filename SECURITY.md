# Security policy

## Reporting a vulnerability

Please do not open a public issue for security problems.

Report them privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**, or go to https://github.com/sasivardhini/fereld/security/advisories/new.

Include what you found, how to reproduce it, and which part is affected (control plane, worker, SDK, CLI, MCP server or dashboard). Fereld is maintained by one person, so I can't promise a fixed response time, but I aim to acknowledge reports within a week and will tell you when a fix is released.

## Supported versions

Fereld is a developer preview. Only the latest commit on `main` and the latest release receive fixes. Older versions are not patched. Past problems are in the [security advisories](https://github.com/sasivardhini/fereld/security/advisories).

[Releases](https://github.com/sasivardhini/fereld/releases) are built from `v*` tags by [release.yml](.github/workflows/release.yml). Each one carries a CycloneDX SBOM, a `SHA256SUMS` file and build provenance attestations, which you can check with `gh attestation verify <file> --repo sasivardhini/fereld`.

## Scope and current limits

Fereld is meant for code you trust, on machines you control. Known gaps are listed in [docs/LIMITATIONS.md](docs/LIMITATIONS.md). In particular:

- Ordinary Docker tasks are not a security boundary against hostile code. Use the gVisor (`runsc`) sandbox runtime for untrusted code.
- No independent security review or penetration test has been done.
