# Community Hardware Qualification Program (₹0 Budget)

Contributors with NVIDIA GPUs, bare-metal KVM (Firecracker/Kata), or multi-node clusters can run reproducible qualification scripts and submit results via GitHub Issues or Pull Requests.

## 1. NVIDIA GPU & Docker `--gpus` Check
```bash
python scripts/qualify_cuda.py
```
On machines without an NVIDIA GPU, the script outputs `"status": "BLOCKED_EXTERNAL"`.

## 2. Environment Diagnostics
```bash
python scripts/doctor.py --json
```

Include the exact JSON output, OS/kernel version, and commit SHA in your report.
