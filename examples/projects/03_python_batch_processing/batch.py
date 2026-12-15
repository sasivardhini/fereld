"""Parallel Python batch processing example using fereld.App.map."""
import fereld

app = fereld.App("python-batch-processing")


@app.function(cpu=1.0, retries=2)
def process_chunk(chunk_id: int) -> dict:
    total = sum(i * i for i in range(chunk_id * 100, (chunk_id + 1) * 100))
    return {"chunk_id": chunk_id, "sum_of_squares": total}


if __name__ == "__main__":
    results = list(app.map(process_chunk, range(8)))
    print(f"Processed {len(results)} chunks:", results[:2])
