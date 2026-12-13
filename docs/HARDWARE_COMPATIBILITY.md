# Hardware Compatibility Matrix

| Target Hardware | Support Status | Verification Command |
| --- | --- | --- |
| Linux x86_64 (`amd64`) CPU | `INTEGRATION_VERIFIED` | `./install.sh --doctor` / `python scripts/doctor.py --json` |
| macOS / Linux `arm64` CPU | `INTEGRATION_VERIFIED` | `./install.sh --doctor` (verified on `darwin/arm64`) |
| NVIDIA GPU (`nvidia-smi` + Docker `--gpus`) | `BLOCKED_EXTERNAL` | `python scripts/qualify_cuda.py` |
| gVisor (`runsc`) Sandbox | `INTEGRATION_VERIFIED` (CI Linux) | `.github/workflows/ci.yml` (`gvisor` job) |
| Firecracker / Kata KVM | `BLOCKED_EXTERNAL` | Requires bare-metal KVM host |
