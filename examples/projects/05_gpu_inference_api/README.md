# GPU Inference

> **This example has NOT yet been run on an NVIDIA GPU.** The code, the GPU request and the device handling are written for one, but no run on real GPU hardware has been recorded. If you run it, please report the output.

[`infer.py`](infer.py) runs real text generation on a Fereld worker's GPU. The `generate` function requests any NVIDIA GPU (`gpu="any"`), loads a small Hugging Face causal language model (`distilgpt2` by default) with `transformers` + `torch` onto `cuda`, generates up to 256 new tokens greedily, and returns the completion with the device, GPU name, `CUDA_VISIBLE_DEVICES`, and load and generation times.

Without CUDA the function raises an error instead of silently using the CPU. CPU mode is opt-in: `GPU_EXAMPLE_ALLOW_CPU=1` requests no GPU and runs on the CPU, and the result says `"device": "cpu"`.

It is called as a function (`generate.remote(...)`), not exposed over HTTP: Fereld web endpoints in this version accept only `gpu=True/False` and receive no secrets.

## Prerequisites

- A Fereld control plane and a worker on a Linux x86_64 host with an NVIDIA GPU, the NVIDIA driver, and the NVIDIA Container Toolkit. Check on that host: `docker run --rm --gpus all ubuntu nvidia-smi`.
- The worker must report its GPU: `fereld status` should list it under `GPUs`.
- Internet access from the worker for PyPI (image build) and the Hugging Face Hub (model download at run time).

## Resource requirements

- 1 NVIDIA GPU (any; `distilgpt2` needs under 1 GB of GPU memory), 2 CPUs, 8 GiB RAM.
- Image: `python:3.10-slim` plus `torch` and `transformers`, several GB on disk (torch's CUDA libraries). The first build takes several minutes.
- Model download: about 350 MB for `distilgpt2`, repeated on every run because nothing caches it (see Known limitations).

## Commands

Run from the repository root.

```bash
fereld status                                    # the worker should list its GPU
.venv/bin/python examples/projects/05_gpu_inference_api/infer.py "Running your own GPU cluster means"
.venv/bin/python examples/projects/05_gpu_inference_api/infer.py "Hello" --max-new-tokens 48

# Another model (any causal LM on the Hugging Face Hub that fits the GPU)
GPU_EXAMPLE_MODEL=sshleifer/tiny-gpt2 .venv/bin/python examples/projects/05_gpu_inference_api/infer.py "Hello"

# Explicit CPU fallback: no GPU is requested
GPU_EXAMPLE_ALLOW_CPU=1 .venv/bin/python examples/projects/05_gpu_inference_api/infer.py "Hello"
```

## Expected output

The shape of the result. Values are placeholders, not from a recorded run:

```json
{
  "model": "distilgpt2",
  "device": "cuda",
  "gpu_name": "<GPU name from torch.cuda.get_device_name(0)>",
  "cuda_visible_devices": "GPU-<uuid allocated by the scheduler>",
  "torch": "<torch version>",
  "torch_cuda": "<CUDA version torch was built with>",
  "prompt": "Running your own GPU cluster means",
  "completion": "<32 tokens of generated text>",
  "new_tokens": 32,
  "load_seconds": 0.0,
  "generate_seconds": 0.0
}
```

## Verification

- On a GPU worker: `"device": "cuda"`, a non-empty `gpu_name`, `cuda_visible_devices` equal to the GPU UUID the scheduler allocated (compare with `nvidia-smi -L` on the worker), and a non-empty `completion`. While it runs, `nvidia-smi` on the worker shows a `python` process.
- What was checked: the script compiles and imports; `tests/test_example_projects.py` checks that `generate` requests `gpu="any"` by default and no GPU with `GPU_EXAMPLE_ALLOW_CPU=1`, and tests `select_device`.
- Not yet checked: any run of `generate`, on GPU or CPU. The image build and model download have not been run.

## Troubleshooting

- `No matching worker capacity available (503)`: no worker reports a free NVIDIA GPU. Check `fereld status` and `nvidia-smi` on the worker host.
- `GPU requested, but host has no NVIDIA GPU passthrough`: the worker found no NVIDIA GPU. Install the NVIDIA Container Toolkit and restart Docker and the worker.
- `CUDA is not available in this container`: the container started without GPU access, or the host is not x86_64 (torch wheels from PyPI for Linux aarch64 are CPU-only). Run `nvidia-smi` inside a container on that host.
- Model download errors: the worker needs access to `huggingface.co`. Gated models also need a token, which this example does not pass.
- Logs: `fereld logs <task_id>`.

## Cleanup

Nothing persists apart from the built image on the worker; remove it with `docker image rm` if you need the disk space (`docker images 'fereld-cache'`).

## Known limitations

- The model is downloaded and loaded on every call. For repeated use, cache weights in a `fereld.Volume` mounted at `HF_HOME`, or keep the model in memory with `@app.cls` and `@fereld.enter`.
- One GPU per call; no batching, streaming or multi-GPU.
- Greedy decoding, so output is deterministic for a given model and prompt.
