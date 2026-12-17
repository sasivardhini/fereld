# OpenSSF Best Practices: self-assessment

This is the maintainer's own check of Fereld against the [OpenSSF Best Practices](https://www.bestpractices.dev/) **passing** criteria. It has not been submitted, and Fereld does **not** hold the badge. To apply, register the project at https://www.bestpractices.dev/ and answer the questionnaire there; this page is the working draft for that.

Status values: **Met**, **Unmet**, **N/A**, or **Unknown** (cannot be answered from the repository alone). "MUST" criteria block the badge; "SHOULD" and "SUGGESTED" do not, but SHOULD needs a justification if unmet.

Assessed against the repository as of December 2026. Re-check after changes.

## Summary

| Area | Met | Unmet | N/A or Unknown |
| --- | --- | --- | --- |
| Basics | 13 | 0 | 0 |
| Change control | 6 | 1 | 2 |
| Reporting | 5 | 0 | 3 |
| Quality | 12 | 1 | 0 |
| Security | 10 | 2 | 4 |
| Analysis | 3 | 2 | 3 |

Blocking gaps for "passing" (MUST): none clearly unmet, but `version_unique` has no tagged release yet and `vulnerabilities_fixed_60_days` needs a dependency scan to confirm. Most important SHOULD gap: secrets encryption is a hand-built construction (`crypto_call`).

## Basics

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| description_good | MUST | Met | README first paragraph; GitHub repository description |
| interact | MUST | Met | README links to issues, CONTRIBUTING.md, SECURITY.md |
| contribution | MUST | Met | [CONTRIBUTING.md](../CONTRIBUTING.md) |
| contribution_requirements | SHOULD | Met | CONTRIBUTING.md: one change per PR, tests required, CI must pass, AI-use policy |
| floss_license | MUST | Met | Apache License 2.0 |
| floss_license_osi | SUGGESTED | Met | Apache-2.0 is OSI-approved |
| license_location | MUST | Met | [LICENSE](../LICENSE) in repository root |
| documentation_basics | MUST | Met | README quickstart, [hosting guide](hosting.md), [architecture](ARCHITECTURE.md) |
| documentation_interface | MUST | Met | [API and SDK](API_AND_SDK.md); `fereld --help` |
| sites_https | MUST | Met | GitHub only, served over HTTPS |
| discussion | MUST | Met | GitHub issues and pull requests (searchable, URL-addressable) |
| english | SUGGESTED | Met | All docs and code in English |
| maintained | MUST | Met | Active commits in December 2026 |

## Change control

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| repo_public | MUST | Met | https://github.com/sasivardhini/fereld |
| repo_track | MUST | Met | Git history |
| repo_interim | MUST | Met | Work happens in public branches and pull requests |
| repo_distributed | SUGGESTED | Met | Git |
| version_unique | MUST | Unknown | Versions are set in `sdk/pyproject.toml` and listed in CHANGELOG.md, but no git tag or GitHub release exists yet. Becomes Met with the first tagged release via [release.yml](../.github/workflows/release.yml) |
| version_semver | SUGGESTED | Met | `MAJOR.MINOR.PATCH` versions |
| version_tags | SUGGESTED | Unmet | No release tags yet |
| release_notes | MUST | Met | [CHANGELOG.md](../CHANGELOG.md), human-written |
| release_notes_vulns | MUST | N/A | No publicly known vulnerabilities fixed in a release so far |

## Reporting

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| report_process | MUST | Met | GitHub issues |
| report_tracker | SHOULD | Met | GitHub issues |
| report_responses | MUST | N/A | No bug reports from others yet (all issues/PRs so far are the maintainer's own). Answer again once reports arrive |
| enhancement_responses | SHOULD | N/A | Same: no enhancement requests from others yet |
| report_archive | MUST | Met | GitHub issues are public and searchable |
| vulnerability_report_process | MUST | Met | [SECURITY.md](../SECURITY.md) |
| vulnerability_report_private | MUST | Met | GitHub private vulnerability reporting is enabled |
| vulnerability_report_response | MUST | Unknown | SECURITY.md commits to acknowledging within a week; no reports received yet, so there is no track record |

## Quality

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| build | MUST | Met | `python -m build sdk/`, `npm run build`, Dockerfiles in `deploy/docker/` |
| build_common_tools | SUGGESTED | Met | pip/setuptools, npm, Docker |
| build_floss_tools | SHOULD | Met | All build tools are FLOSS |
| test | MUST | Met | `tests/`, run with `python -m unittest`; documented in CONTRIBUTING.md |
| test_invocation | SHOULD | Met | Standard `python -m unittest discover -s tests` |
| test_most | SUGGESTED | Met | CI enforces 90% coverage on core control-plane modules; other modules are not gated |
| test_continuous_integration | SUGGESTED | Met | [ci.yml](../.github/workflows/ci.yml) on every push and PR |
| test_policy | MUST | Met | CONTRIBUTING.md: "Add or update a test that fails without your change" |
| tests_are_added | MUST | Met | Recent feature PRs add tests (e.g. `tests/test_recovery.py`, `tests/test_stack_teardown.py`) |
| tests_documented_added | SUGGESTED | Met | CONTRIBUTING.md |
| warnings | MUST | Met | Ruff in CI; `tsc` type-checking for the TypeScript SDK and dashboard |
| warnings_fixed | MUST | Met | CI fails on Ruff findings in the checked modules |
| warnings_strict | SUGGESTED | Unmet | Ruff runs only rules E, F, W, and in CI only on a listed subset of control-plane modules |

## Security

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| know_secure_design | MUST | Met (self-attested) | [THREAT_MODEL.md](THREAT_MODEL.md); fail-closed defaults described in [LIMITATIONS.md](LIMITATIONS.md) |
| know_common_errors | MUST | Met (self-attested) | Threat model covers injection, credential exposure, container escape |
| crypto_published | MUST | Met | SHA-256, HMAC-SHA256 only |
| crypto_call | SHOULD | Unmet | Stored secrets are encrypted with a hand-built HMAC-SHA256 keystream plus HMAC tag (`control_plane/security.py`), rather than a vetted AEAD such as AES-GCM from the `cryptography` library. Built from standard primitives, but not reviewed |
| crypto_floss | MUST | Met | Python standard library (`hashlib`, `hmac`, `secrets`) |
| crypto_keylength | MUST | Met | 256-bit keys |
| crypto_working | MUST | Met | No MD5/SHA-1 for security purposes found |
| crypto_weaknesses | SHOULD | Unmet | If `FERELD_MASTER_KEY`, admin key and cluster token are all unset, the secrets key is derived from a fixed string (`control_plane/security.py`, `_master_key_bytes`). Should fail closed instead |
| crypto_pfs | SHOULD | N/A | TLS is terminated by Caddy, which supports forward-secret cipher suites by default; Fereld does not implement TLS itself |
| crypto_password_storage | MUST | N/A | No user passwords are stored. API keys are high-entropy random tokens stored as SHA-256 hashes |
| crypto_random | MUST | Met | `secrets.token_urlsafe` / `token_bytes` for keys, nonces and tokens |
| delivery_mitm | MUST | Met | Source and releases delivered over HTTPS from GitHub; releases get provenance attestations ([release.yml](../.github/workflows/release.yml)) |
| delivery_unsigned | MUST | Met | No hash retrieved over plain HTTP |
| vulnerabilities_fixed_60_days | MUST | Unknown | No published advisories. Needs a dependency vulnerability scan (Dependabot alerts, enabled by [dependabot.yml](../.github/dependabot.yml)) to confirm none of medium+ severity are older than 60 days |
| vulnerabilities_critical_fixed | SHOULD | Unknown | CI runs Trivy for CRITICAL findings; no history of reports to measure against |
| no_leaked_credentials | MUST | Met | Trivy secret scan in CI; credentials in CI files are throwaway values for disposable test databases |

## Analysis

| Criterion | Level | Status | Evidence |
| --- | --- | --- | --- |
| static_analysis | MUST | Met | Ruff (lint) and Trivy (misconfiguration) in CI. Weak: no security-focused analyser such as CodeQL or Bandit |
| static_analysis_common_vulnerabilities | SUGGESTED | Unmet | No security-focused static analysis yet |
| static_analysis_fixed | MUST | Met | CI blocks merges on Ruff and Trivy findings |
| static_analysis_often | SUGGESTED | Met | Every push |
| dynamic_analysis | SUGGESTED | Unmet | No fuzzing or sanitiser runs |
| dynamic_analysis_unsafe | SUGGESTED | N/A | No memory-unsafe languages in the project |
| dynamic_analysis_enable_assertions | SUGGESTED | N/A | Not applicable without dynamic analysis |
| dynamic_analysis_fixed | MUST | N/A | No dynamic analysis findings exist |

## Next steps that would improve the answers

1. Push the first `v*` tag so `version_unique` and `version_tags` are met.
2. Replace the hand-built secrets cipher with AES-GCM from `cryptography`, and refuse to start without a master key in non-dev mode.
3. Add CodeQL (or Bandit) for Python and JavaScript.
4. Widen Ruff to all of `control_plane/`, `agent/` and `sdk/fereld/`.
5. Check Dependabot alerts after enabling `dependabot.yml`, then answer `vulnerabilities_fixed_60_days`.

The [OpenSSF Scorecard workflow](../.github/workflows/scorecard.yml) measures some of the same things automatically and publishes the result at https://scorecard.dev/viewer/?uri=github.com/sasivardhini/fereld after its first run on `main`.
