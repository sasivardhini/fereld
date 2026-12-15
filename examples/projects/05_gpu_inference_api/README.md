# GPU Inference API

Dispatches GPU inference workloads to workers with exclusive NVIDIA GPU UUID allocation (`gpu="any"` or `gpu="A100"`), plus a `fereld.yaml` manifest for vLLM + API gateway.

```bash
fereld manifest plan examples/projects/05_gpu_inference_api/fereld.yaml
python examples/projects/05_gpu_inference_api/infer.py
```
