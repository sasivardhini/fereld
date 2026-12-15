"""Minimal private document search (RAG) client example on Fereld."""
import math
import fereld

app = fereld.App("private-rag-example")


@app.function(cpu=1.0)
def rank_documents(query_terms: list[str], docs: list[str]) -> list[dict]:
    scored = []
    qset = {t.lower() for t in query_terms}
    for idx, doc in enumerate(docs):
        words = doc.lower().split()
        hits = sum(1 for w in words if w.strip(".,!?") in qset)
        score = hits / math.sqrt(max(1, len(words)))
        scored.append({"doc_id": idx, "score": round(score, 4), "preview": doc[:80]})
    return sorted(scored, key=lambda d: d["score"], reverse=True)


if __name__ == "__main__":
    docs = [
        "Fereld runs containers and GPU tasks on machines you already own.",
        "PostgreSQL stores durable manifest deployments and fencing tokens.",
    ]
    print(app.run_remote(rank_documents, ["gpu", "machines"], docs))
