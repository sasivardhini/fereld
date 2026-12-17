# Governance

This page describes how Fereld is run today, how decisions are made, and what happens if the maintainer stops being available. It describes the project as it is, not as it might become.

## Current model: single maintainer

Fereld has one maintainer, listed in [MAINTAINERS.md](MAINTAINERS.md). That person:

- reviews and merges pull requests,
- decides what goes on the [roadmap](ROADMAP.md),
- handles private security reports ([SECURITY.md](SECURITY.md)),
- cuts releases and holds the only write and release rights on the GitHub repository.

This is a bus-factor-of-one project. If you depend on it, read [docs/CONTINUITY.md](docs/CONTINUITY.md), which explains how to keep running without the project.

## How decisions are made

- **Small changes** (bug fixes, docs, tests, dependency updates): a pull request that passes CI and is reviewed by the maintainer is merged. No other process.
- **Larger changes** (new subsystems, breaking API or CLI changes, new runtime dependencies, changes to the security model): open an issue first describing the problem and the proposed approach. The maintainer decides after discussion in the issue, and writes the reason in the issue when declining. Architectural decisions that need a lasting record are written up as an ADR in `docs/` (see [docs/ADR-001-durable-scheduler.md](docs/ADR-001-durable-scheduler.md)).
- **Security fixes** are handled privately and released before public discussion, as described in [SECURITY.md](SECURITY.md).
- Discussion happens in public GitHub issues and pull requests. Decisions are not made in private channels, except for undisclosed vulnerabilities.

The maintainer has the final say while the project has one maintainer. When there are two or more maintainers, decisions that are contested in review need agreement from a majority of maintainers; a tie keeps the status quo.

## Adding a maintainer with release rights

The project is looking for a second maintainer (see [MAINTAINERS.md](MAINTAINERS.md#seeking-a-second-maintainer)). The path is:

1. **Contribute in the open.** A sustained record of merged pull requests and helpful reviews over several months, including at least one non-trivial change to the control plane, worker or CLI.
2. **Nomination.** The existing maintainer (or the contributor, by asking in an issue) proposes adding them. The proposal is a public pull request that edits MAINTAINERS.md.
3. **Agreement.** The existing maintainers approve the pull request. With one maintainer, that maintainer decides.
4. **Access granted, in this order:**
   - GitHub "Maintain" role on the repository (triage, merge),
   - after a probation period of at least one release cycle, "Admin" role and the right to push release tags,
   - enrollment as a private vulnerability report recipient,
   - if the project publishes to a package registry by then, owner rights on that registry project.
5. **Two-person setup.** Once a second maintainer has release rights, branch protection on `main` should require one approving review from someone other than the author.

Maintainers must enable two-factor authentication on GitHub and on any package registry.

A maintainer can step down at any time by opening a pull request that moves them to an "Emeritus" section of MAINTAINERS.md. Access is removed when they step down or after 12 months with no activity, after asking them first.

## If the maintainer is unavailable

"Unavailable" means no response to issues, pull requests or security reports for 60 days, with no notice given.

- **With a second maintainer in place:** they take over all duties, including releases and security reports, and record the change in MAINTAINERS.md.
- **With no second maintainer (the situation today):** nobody else can merge, release or respond to private vulnerability reports. In that case:
  - The code stays available under the Apache License 2.0. Anyone may fork it, rename it and keep developing it; the license allows this without asking.
  - Deployments keep running: Fereld does not phone home and has no licence server. The control plane, workers and hosted apps run on your machines with Docker. See [docs/CONTINUITY.md](docs/CONTINUITY.md) for building from source and exporting data.
  - A fork that wants to be recognised as the successor should say so in an issue on this repository, so users can find it.

The maintainer intends to archive the repository with a pointer to any successor if they decide to stop working on it, rather than leaving it silently unmaintained.

## Changes to this document

Changes to governance are made by pull request and need the same agreement as adding a maintainer.
