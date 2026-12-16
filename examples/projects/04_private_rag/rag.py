"""Private RAG on Fereld: ingest -> embed -> retrieve (cosine) -> generate.

Embeddings and generation come from an Ollama server over its HTTP API
(/api/embed and /api/generate). Retrieval is cosine similarity over the
embedding vectors. Documents, vectors and prompts stay on machines you run.

Usage:
    python rag.py "How many vacation days do new employees get?"            # on a Fereld worker
    python rag.py --local "How many vacation days do new employees get?"    # in this process
    python rag.py --local --retrieve-only "expense receipts"                # skip generation
    python rag.py --docs ./my_docs "question"                               # your .txt/.md files

Environment:
    OLLAMA_URL       Ollama base URL (default http://127.0.0.1:11434, the port in fereld.yaml).
                     For worker runs, loopback hosts are rewritten to host.docker.internal.
    RAG_EMBED_MODEL  Embedding model (default nomic-embed-text)
    RAG_GEN_MODEL    Generation model (default qwen2.5:0.5b)
"""
import argparse
import json
import math
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import fereld

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
EMBED_MODEL = os.getenv("RAG_EMBED_MODEL", "nomic-embed-text")
GEN_MODEL = os.getenv("RAG_GEN_MODEL", "qwen2.5:0.5b")

SAMPLE_DOCS = {
    "vacation.md": (
        "Vacation policy. New employees receive 18 paid vacation days per year, "
        "accrued monthly from the start date. After three years of service the "
        "allowance rises to 24 days. Up to 5 unused days may be carried into the "
        "next calendar year; the rest expire on 31 March."
    ),
    "expenses.md": (
        "Expense policy. Submit receipts within 30 days of purchase through the "
        "finance portal. Meals while travelling are reimbursed up to 60 EUR per day. "
        "Purchases above 500 EUR need written approval from your manager before "
        "you buy anything."
    ),
    "oncall.md": (
        "On-call rotation. Each engineer is on call for one week every six weeks. "
        "Pages must be acknowledged within 15 minutes. The on-call engineer gets "
        "one day off in lieu after a week with more than three night-time pages."
    ),
    "security.md": (
        "Security basics. Laptops must use full-disk encryption and lock after "
        "5 minutes idle. Report lost devices to security within one hour. "
        "Production credentials are never stored in source code or chat."
    ),
}


# ---------------------------------------------------------------- ingest

def chunk_text(text: str, max_words: int = 80, overlap: int = 20) -> list:
    """Splits text into windows of max_words words; each window overlaps the previous by overlap words."""
    if max_words <= 0 or not 0 <= overlap < max_words:
        raise ValueError("need max_words > 0 and 0 <= overlap < max_words")
    words = text.split()
    if not words:
        return []
    step = max_words - overlap
    chunks = []
    for start in range(0, len(words), step):
        chunks.append(" ".join(words[start:start + max_words]))
        if start + max_words >= len(words):
            break
    return chunks


def load_docs(directory: str) -> dict:
    """Reads every .txt and .md file under directory into {relative_path: text}."""
    root = Path(directory)
    if not root.is_dir():
        raise ValueError(f"{directory} is not a directory")
    docs = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix.lower() in (".txt", ".md"):
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                docs[str(path.relative_to(root))] = text
    if not docs:
        raise ValueError(f"no .txt or .md files found in {directory}")
    return docs


# ---------------------------------------------------------------- embed + retrieve

def cosine_similarity(a, b) -> float:
    if len(a) != len(b):
        raise ValueError(f"vector length mismatch: {len(a)} != {len(b)}")
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def build_index(docs: dict, embed_fn, max_words: int = 80, overlap: int = 20) -> list:
    """Chunks every document and embeds all chunks with a single embed_fn call."""
    entries = []
    for source, text in docs.items():
        for chunk_id, chunk in enumerate(chunk_text(text, max_words, overlap)):
            entries.append({"source": source, "chunk_id": chunk_id, "text": chunk})
    if not entries:
        raise ValueError("no text to index")
    vectors = embed_fn([e["text"] for e in entries])
    if len(vectors) != len(entries):
        raise RuntimeError(f"embedder returned {len(vectors)} vectors for {len(entries)} chunks")
    for entry, vec in zip(entries, vectors):
        entry["embedding"] = list(vec)
    return entries


def retrieve(index: list, query_embedding, k: int = 3) -> list:
    """Returns the k chunks with the highest cosine similarity to the query, best first."""
    scored = [
        {"source": e["source"], "chunk_id": e["chunk_id"], "text": e["text"],
         "score": cosine_similarity(query_embedding, e["embedding"])}
        for e in index
    ]
    scored.sort(key=lambda h: h["score"], reverse=True)
    return scored[:max(1, k)]


# ---------------------------------------------------------------- generate

def build_prompt(question: str, hits: list) -> str:
    context = "\n\n".join(f"[{i + 1}] ({h['source']}) {h['text']}" for i, h in enumerate(hits))
    return (
        "Answer the question using only the context below. If the context does not "
        "contain the answer, say you don't know. Cite sources like [1].\n\n"
        f"Context:\n{context}\n\nQuestion: {question}\nAnswer:"
    )


def answer_question(question: str, docs: dict, embed_fn, generate_fn, k: int = 3, retrieve_only: bool = False) -> dict:
    index = build_index(docs, embed_fn)
    query_vec = embed_fn([question])[0]
    hits = retrieve(index, query_vec, k)
    sources = [{"source": h["source"], "chunk_id": h["chunk_id"], "score": round(h["score"], 4)} for h in hits]
    result = {"question": question, "chunks_indexed": len(index), "sources": sources}
    if not retrieve_only:
        result["answer"] = generate_fn(build_prompt(question, hits)).strip()
    return result


# ---------------------------------------------------------------- Ollama HTTP client

def _post_json(url: str, payload: dict, timeout: float = 120.0) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Ollama {url} returned HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Cannot reach Ollama at {url}: {exc.reason}") from exc


def ollama_embed(base_url: str, model: str, texts: list) -> list:
    data = _post_json(f"{base_url.rstrip('/')}/api/embed", {"model": model, "input": list(texts)})
    vectors = data.get("embeddings")
    if not vectors:
        raise RuntimeError(f"Ollama returned no embeddings for model '{model}': {str(data)[:200]}")
    return vectors


def ollama_generate(base_url: str, model: str, prompt: str) -> str:
    data = _post_json(
        f"{base_url.rstrip('/')}/api/generate",
        {"model": model, "prompt": prompt, "stream": False, "options": {"temperature": 0}},
    )
    if "response" not in data:
        raise RuntimeError(f"Ollama returned no response for model '{model}': {str(data)[:200]}")
    return data["response"]


def container_url(url: str) -> str:
    """Rewrites a loopback URL so a worker container can reach the host via host.docker.internal."""
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() in ("localhost", "127.0.0.1", "::1"):
        netloc = "host.docker.internal" + (f":{parsed.port}" if parsed.port else "")
        return urlunparse(parsed._replace(netloc=netloc))
    return url


def run_pipeline(question: str, docs: dict, base_url: str, embed_model: str, gen_model: str,
                 k: int = 3, retrieve_only: bool = False) -> dict:
    result = answer_question(
        question, docs,
        embed_fn=lambda texts: ollama_embed(base_url, embed_model, texts),
        generate_fn=lambda prompt: ollama_generate(base_url, gen_model, prompt),
        k=k, retrieve_only=retrieve_only,
    )
    result["embed_model"] = embed_model
    result["gen_model"] = None if retrieve_only else gen_model
    return result


# ---------------------------------------------------------------- Fereld

app = fereld.App("private-rag")

# Not secret: forwards the Ollama location and model names into the worker container.
_rag_env = fereld.Secret.from_dict({
    "OLLAMA_URL": container_url(os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL)),
    "RAG_EMBED_MODEL": EMBED_MODEL,
    "RAG_GEN_MODEL": GEN_MODEL,
})


@app.function(cpu=1.0, memory="512MiB", timeout=600, secrets=[_rag_env])
def rag_query(question: str, docs: dict, k: int = 3, retrieve_only: bool = False) -> dict:
    import socket
    result = run_pipeline(
        question, docs, os.environ["OLLAMA_URL"],
        os.environ["RAG_EMBED_MODEL"], os.environ["RAG_GEN_MODEL"], k, retrieve_only,
    )
    result["ran_on"] = socket.gethostname()
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Private RAG on Fereld with Ollama")
    parser.add_argument("question", nargs="?", default="How many vacation days do new employees get?")
    parser.add_argument("--docs", help="Directory of .txt/.md files (default: built-in sample handbook)")
    parser.add_argument("-k", type=int, default=3, help="Number of chunks to retrieve")
    parser.add_argument("--local", action="store_true", help="Run in this process instead of on a Fereld worker")
    parser.add_argument("--retrieve-only", action="store_true", help="Embed and retrieve, skip generation")
    args = parser.parse_args(argv)

    docs = load_docs(args.docs) if args.docs else SAMPLE_DOCS
    if args.local:
        result = run_pipeline(args.question, docs, os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL),
                              EMBED_MODEL, GEN_MODEL, args.k, args.retrieve_only)
    else:
        result = rag_query.remote(args.question, docs, k=args.k, retrieve_only=args.retrieve_only)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
