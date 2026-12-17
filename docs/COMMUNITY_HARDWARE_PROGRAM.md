# Community hardware testing

Contributors with NVIDIA GPUs, bare-metal KVM (Firecracker/Kata), or multi-node clusters can run reproducible qualification scripts and submit results via GitHub Issues or Pull Requests.

## 1. NVIDIA GPU & Docker `--gpus` Check
```bash
python scripts/qualify_cuda.py
```
On machines without an NVIDIA GPU, the script outputs `"status": "BLOCKED_EXTERNAL"`.

## 2. Fereld scheduler and GPU execution

The direct Docker check above does not test the scheduler. Enroll a trusted NVIDIA worker in a dedicated region (one worker only), then run the following from a configured Fereld SDK environment. Choose a trusted CUDA/PyTorch image with the same Python minor as the SDK client. Prefer an image digest rather than a mutable tag. Use disposable infrastructure; this launches a real container.

```sh
python scripts/qualify_fereld_gpu.py --worker-id WORKER_ID --region gpu-qualification \
  --image YOUR_TRUSTED_CUDA_IMAGE --out gpu-dispatch.json
```

Replace the placeholders with your own values. The script requires a completed GPU task on the specified worker, exactly one visible CUDA device, a correct matrix product and matching task metadata. Missing prerequisites, timeout or failed evidence exit nonzero. The report is not a multi-GPU, throughput, isolation or production reliability qualification. Inspect the task ID and stop any outstanding task after a timeout. Do not submit credentials or unreviewed logs.

## 3. Environment Diagnostics
```bash
python scripts/doctor.py --json
```

Include the exact JSON output, OS/kernel version, and commit SHA in your report.
