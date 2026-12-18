# Working on Fereld

Fereld is a developer preview for trusted operators. Read [deployment profiles](docs/DEPLOYMENT_PROFILES.md) and [test evidence](docs/RELEASE_QUALIFICATION.md) before changing support claims.

## Changes

- Fix a specific user problem. Prefer improving a supported workflow over adding another experimental integration.
- Preserve security boundaries, data compatibility, and documented limitations. Do not remove working features merely to simplify the marketing page.
- Do not claim a feature is qualified from a mock, a unit test, or an example that has not run. Record the actual environment and result.
- Keep comments that explain invariants, failures, concurrency or security. Remove comments that only repeat code when editing that code.
- Follow [DESIGN.md](DESIGN.md) for UI work. No fabricated states, metrics or social proof. Do not display an unknown value as zero or a configured resource as healthy.
- Add regression tests for behavior changes. Report tests not run. Never claim CI or a manual check passed before seeing the result.
- Keep preview and trusted-workload warnings visible. Review changes in a pull request before merging.
