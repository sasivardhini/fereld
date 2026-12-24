# Community hardware testing

Contributors with NVIDIA GPUs, bare-metal KVM (Firecracker/Kata), or multi-node clusters can run reproducible qualification scripts and submit results via GitHub Issues or Pull Requests.

## 1. NVIDIA GPU & Docker `--gpus` Check
```bash
python scripts/qualify_cuda.py
```
The check uses a pinned Linux amd64 PyTorch image. It selects each enumerated GPU by UUID in a separate container and verifies the matrix result. A pass covers individual devices only. It does not establish multi-GPU communication, Fereld scheduling or inference throughput. The inventory includes device identifiers. Review and redact them before public sharing.

Missing hardware reports `BLOCKED_EXTERNAL` and exits 2. A failed computation exits 1. The `--no-docker` option reports `INVENTORY_ONLY` when devices are present.

## 2. Environment Diagnostics
```bash
python scripts/doctor.py --json
```

Include the exact JSON output, OS/kernel version, and commit SHA in your report.
