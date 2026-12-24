# Hardware Compatibility Matrix

| Target Hardware | Support Status | Verification Command |
| --- | --- | --- |
| Linux x86_64 (`amd64`) CPU | `INTEGRATION_VERIFIED` | `./install.sh --doctor` / `python scripts/doctor.py --json` |
| macOS / Linux `arm64` CPU | `INTEGRATION_VERIFIED` | `./install.sh --doctor` (verified on `darwin/arm64`) |
| NVIDIA GPU (`nvidia-smi` + PyTorch CUDA) | `INTEGRATION_VERIFIED` | Verified on Linux `x86_64` Tesla T4 (`15360 MiB`, driver `580.82.07`, CUDA `13.0`, `1024x1024` matmul `270.1 ms`) at `58dc1ff` |
| NVIDIA GPU Docker passthrough by device UUID | `BLOCKED_EXTERNAL` | `python scripts/qualify_cuda.py` (requires host with Docker + NVIDIA Container Toolkit) |
| gVisor (`runsc`) Sandbox | `INTEGRATION_VERIFIED` (CI Linux) | `.github/workflows/ci.yml` (`gvisor` job) |
| Firecracker / Kata KVM | `BLOCKED_EXTERNAL` | Requires bare-metal KVM host |
