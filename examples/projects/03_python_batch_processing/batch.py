"""Parallel Python batch processing on Fereld workers with RemoteFunction.starmap.

Splits the range [0, chunks * chunk_size) into chunks, computes the sum of squares
of each chunk in its own container, then checks every result against the
closed-form answer computed locally.

Usage:
    python batch.py                              # 8 chunks of 100,000 numbers
    python batch.py --chunks 32 --chunk-size 1000000
"""
import argparse
import json
import sys
import time

import fereld


def chunk_bounds(chunk_id: int, chunk_size: int) -> tuple:
    if chunk_id < 0 or chunk_size <= 0:
        raise ValueError("chunk_id must be >= 0 and chunk_size > 0")
    return chunk_id * chunk_size, (chunk_id + 1) * chunk_size


def sum_of_squares_closed_form(start: int, stop: int) -> int:
    """Sum of i*i for start <= i < stop, using n(n+1)(2n+1)/6."""
    def s(n):
        return n * (n + 1) * (2 * n + 1) // 6 if n > 0 else 0
    return s(stop - 1) - s(start - 1)


app = fereld.App("python-batch-processing")


@app.function(cpu=0.5, memory="256MiB", retries=2, timeout=300)
def process_chunk(chunk_id: int, chunk_size: int) -> dict:
    """The real work: an explicit loop, so each container does measurable CPU work."""
    import socket
    start, stop = chunk_bounds(chunk_id, chunk_size)
    t0 = time.perf_counter()
    total = 0
    for i in range(start, stop):
        total += i * i
    return {
        "chunk_id": chunk_id,
        "start": start,
        "stop": stop,
        "sum_of_squares": total,
        "seconds": round(time.perf_counter() - t0, 3),
        "container": socket.gethostname(),
    }


def verify(results: list, chunk_size: int) -> list:
    """Returns the chunk_ids whose result differs from the closed form."""
    bad = []
    for r in results:
        start, stop = chunk_bounds(r["chunk_id"], chunk_size)
        if r["sum_of_squares"] != sum_of_squares_closed_form(start, stop):
            bad.append(r["chunk_id"])
    return bad


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Parallel batch processing on Fereld")
    parser.add_argument("--chunks", type=int, default=8)
    parser.add_argument("--chunk-size", type=int, default=100_000)
    args = parser.parse_args(argv)
    if not 1 <= args.chunks <= 1000:
        parser.error("--chunks must be 1-1000")

    t0 = time.perf_counter()
    results = process_chunk.starmap([(i, args.chunk_size) for i in range(args.chunks)])
    wall = time.perf_counter() - t0

    bad = verify(results, args.chunk_size)
    summary = {
        "chunks": len(results),
        "numbers": args.chunks * args.chunk_size,
        "total_sum_of_squares": sum(r["sum_of_squares"] for r in results),
        "distinct_containers": len({r["container"] for r in results}),
        "wall_seconds": round(wall, 2),
        "verified": not bad,
        "mismatched_chunks": bad,
    }
    print(json.dumps({"first_result": results[0], "summary": summary}, indent=2))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
