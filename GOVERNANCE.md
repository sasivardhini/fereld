# Governance

Fereld has one maintainer, listed in [MAINTAINERS.md](MAINTAINERS.md), who reviews and merges changes, handles [security reports](SECURITY.md) and makes releases.

## Decisions

- Small changes need a pull request that passes CI.
- For a new subsystem, a breaking change, a new dependency or a change to the security model, open an issue first. The maintainer decides there and gives the reason.
- Security fixes are handled privately and released before they are discussed in public.

## Adding a maintainer with release rights

A second maintainer is wanted. The way there is several months of merged pull requests and helpful reviews, including at least one substantial change to the control plane, worker or CLI. The proposal is a public pull request that edits MAINTAINERS.md. Maintainers must use two-factor authentication on GitHub and PyPI.

## If the maintainer is unavailable

Today nobody else can merge, release or answer private security reports. If you get no reply for 60 days, treat the project as unmaintained.

- Your deployments keep running. Fereld has no license server and runs on your machines.
- You can [build it from source](docs/GETTING_STARTED.md#run-from-source) and [restore your data](docs/DISASTER_RECOVERY.md) without the project.
- The Apache License 2.0 lets anyone fork, rename and continue it.

If the maintainer decides to stop, they plan to archive the repository and link to a successor if there is one.
