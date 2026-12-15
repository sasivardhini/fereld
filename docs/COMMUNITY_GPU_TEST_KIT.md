# Community GPU Test Kit

Volunteers with NVIDIA GPUs can verify Fereld GPU discovery and Docker CUDA passthrough in one command and share the generated report in a GitHub issue.

## Run

```bash
git clone https://github.com/sasivardhini/fereld.git
cd fereld
python3 scripts/community_gpu_test.py --out community_gpu_report.json
```

If you want to check `nvidia-smi` discovery without pulling the PyTorch CUDA container image:

```bash
python3 scripts/community_gpu_test.py --no-docker
```

## What to submit

Paste the Markdown summary printed to stdout (and optionally attach `community_gpu_report.json`) to a GitHub issue titled `GPU Qualification: <GPU model>`.
