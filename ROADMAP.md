# Roadmap

Fereld is in developer preview. The near-term goal is that someone can install it on their own machines and run real work on it without help.

Next:

- A clean-machine install test on Linux (amd64 and arm64) in CI, with measured time to the first task.
- Rename the remaining `openmodal` import, CLI and environment variable names to `fereld`, keeping the old names as aliases for one release.
- Screenshots and a short recorded demo of a real two-machine setup.
- Reorganize the test suite by feature.

Later, depending on what users need:

- GPU scheduling tested on more than one GPU model.
- vLLM and SGLang serving tested on real GPUs.
- Multi-machine hosting with public TLS certificates.

Hardware-dependent work needs people with that hardware. If you can run tests on a GPU machine or a multi-node setup, see [docs/COMMUNITY_HARDWARE_PROGRAM.md](docs/COMMUNITY_HARDWARE_PROGRAM.md).
