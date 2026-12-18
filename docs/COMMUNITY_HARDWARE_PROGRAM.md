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

The default requests one GPU. Use `--devices 2` to request two physical NVIDIA GPUs on that worker. Choose a PyTorch build that exposes the CUDA device UUID through device properties. Each visible device must match the corresponding scheduler assignment and the registered inventory. The command checks a matrix product on every device and records device IDs and names. Missing prerequisites, timeout or failed evidence exit nonzero. This exercise covers single-worker dispatch only. It does not qualify interconnect throughput, distributed training or tenant isolation. Inspect the task ID and stop any outstanding task after a timeout. Do not submit credentials or unreviewed logs.

## 3. Environment Diagnostics
```bash
python scripts/doctor.py --json
```

Include the exact JSON output, OS/kernel version, and commit SHA in your report.
