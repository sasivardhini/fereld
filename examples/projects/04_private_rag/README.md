# Private RAG with Ollama

A complete retrieval-augmented generation pipeline in one file, [`rag.py`](rag.py):

1. **Ingest**: read documents (a built-in sample handbook, or your `.txt`/`.md` files with `--docs`) and split them into overlapping word windows.
2. **Embed**: embed every chunk and the question with Ollama's `/api/embed` (`nomic-embed-text` by default).
3. **Retrieve**: rank chunks by cosine similarity to the question embedding and keep the top `k`.
4. **Generate**: send the retrieved chunks and the question to Ollama's `/api/generate` (`qwen2.5:0.5b` by default) and return the answer with its sources and scores.

By default the pipeline runs as a Fereld function (`rag_query.remote(...)`) on a worker. `--local` runs the same code in your shell, which is useful for checking Ollama before involving Fereld.

## Prerequisites

- A Fereld control plane and at least one worker (`./fereld_up.sh` from the repository root starts both).
- [Ollama](https://ollama.com) on the control-plane host, with both models pulled:
  ```bash
  ollama pull nomic-embed-text
  ollama pull qwen2.5:0.5b
  ```
- Optional, to let Fereld start Ollama from `fereld.yaml`: the `ollama` binary on the control plane's `PATH`.

## Resource requirements

- Worker task: 1 CPU, 512 MiB, stock `python:3.10-slim` image (standard library only, no pip install).
- Ollama: about 1.5 GB RAM for the two default models. No GPU required.

## Commands

Run from the repository root.

```bash
# Optional: let Fereld start an Ollama server on 127.0.0.1:11434
fereld plan examples/projects/04_private_rag/fereld.yaml
fereld deploy examples/projects/04_private_rag/fereld.yaml

# Check Ollama and retrieval from this shell first
.venv/bin/python examples/projects/04_private_rag/rag.py --local --retrieve-only "expense receipts"
.venv/bin/python examples/projects/04_private_rag/rag.py --local

# Run the pipeline on a Fereld worker
.venv/bin/python examples/projects/04_private_rag/rag.py "How many vacation days do new employees get?"

# Your own documents
.venv/bin/python examples/projects/04_private_rag/rag.py --docs ./my_docs "What is our refund policy?"
```

If Ollama already runs on port 11434 (its default), skip the manifest: `rag.py` uses it as is. Point at another server with `OLLAMA_URL`, and change the models with `RAG_EMBED_MODEL` and `RAG_GEN_MODEL`.

## Expected output

JSON with the top sources and the answer. This is from the run described under Verification:

```json
{
  "question": "How many vacation days do new employees get?",
  "chunks_indexed": 4,
  "sources": [
    {"source": "vacation.md", "chunk_id": 0, "score": 0.8685},
    {"source": "oncall.md", "chunk_id": 0, "score": 0.6146},
    {"source": "expenses.md", "chunk_id": 0, "score": 0.5765}
  ],
  "answer": "New employees receive 18 paid vacation days per year, accrued monthly from the start date. [1]",
  "embed_model": "nomic-embed-text",
  "gen_model": "qwen2.5:7b",
  "ran_on": "80a846fa89cb"
}
```

`ran_on` is the worker container's hostname; `--local` runs omit it. Scores and wording vary by model.

## Verification

- `vacation.md` must be the top source for the default question, and the answer must say 18 days.
- What was checked, on macOS (arm64) with Docker Desktop and Ollama 0.32.1 already running on port 11434, using `nomic-embed-text` and `RAG_GEN_MODEL=qwen2.5:7b`:
  - the worker path end to end on a local cluster (`./fereld_up.sh`); output above. The worker container reached the host's Ollama through `host.docker.internal`;
  - `--local` (same sources, scores and answer) and `--local --retrieve-only`;
  - `fereld plan` and `fereld deploy` of the manifest, with the control plane started with `FERELD_OLLAMA_URL=http://127.0.0.1:11434` (the manifest reused that server: `"status": "ACTIVE"`).
- Not yet checked: the default `qwen2.5:0.5b`, the manifest starting its own `ollama serve`, and Linux workers.
- `tests/test_example_projects.py` tests chunking, cosine ranking and prompt building with a fake embedder, without Ollama.

## Troubleshooting

- `Cannot reach Ollama at ...`: check `curl $OLLAMA_URL/api/tags`. Worker runs rewrite `127.0.0.1`/`localhost` to `host.docker.internal`. On Linux, Docker maps that name to the bridge gateway, so Ollama must listen there too (for example `OLLAMA_HOST=0.0.0.0:11434`; firewall it).
- `HTTP 404 ... model ... not found`: run `ollama pull <model>`.
- `fereld deploy` fails with HTTP 500: the reason is in the control-plane log.
  - `has no healthy endpoint or installed local runtime`: install Ollama on the control-plane host, or set `FERELD_OLLAMA_URL` before starting the control plane.
  - `listen address 127.0.0.1:11434 is unavailable`: Ollama is already running. Start the control plane with `FERELD_OLLAMA_URL=http://127.0.0.1:11434` so the manifest reuses it, or skip the manifest.
- No worker capacity (503): check `fereld status`.

## Cleanup

- No Fereld command removes a manifest deployment. If Fereld started the Ollama server (not one you already ran), stop it: `lsof -nP -iTCP:11434 -sTCP:LISTEN` shows its PID; `kill <PID>`.
- Remove models you no longer need: `ollama rm qwen2.5:0.5b nomic-embed-text`.

## Known limitations

- The index is built in memory on every call: every chunk is embedded again each time. That is fine for a handful of documents; for real corpora, store vectors (for example pgvector or Qdrant). Nothing is persisted.
- Chunking is by word count, not by tokens or document structure.
- The manifest manages only the Ollama server; Fereld does not pull models.
- Document text is sent to the worker as a function argument, so keep each request to a few MB.
