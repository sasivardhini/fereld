#!/usr/bin/env python3
"""Compare the time for a small Fereld job with a plain `docker run` of the same image. Needs a running cluster."""
import argparse
import os
import statistics
import subprocess
import time

import fereld


def timed(fn, count):
    samples = []
    for i in range(count):
        started = time.perf_counter()
        fn(i)
        samples.append(time.perf_counter() - started)
    return samples


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default=os.environ.get("FERELD_SMOKE_IMAGE", "python:3.10-slim"))
    parser.add_argument("--region", help="run on workers in this region only")
    parser.add_argument("--count", type=int, default=15)
    args = parser.parse_args()
    app = fereld.App("job-latency")
    options = {"image": args.image, "timeout": 60, **({"region": args.region} if args.region else {})}

    @app.function(**options)
    def cold(x):
        return x * x

    @app.function(keep_warm=60, **options)
    def warm(x):
        return x * x

    def check(fn, i):
        if fn.remote(i) != i * i:
            raise SystemExit("A job returned the wrong result")

    def docker(_):
        subprocess.run(["docker", "run", "--rm", args.image, "python", "-c", "print(7 * 7)"], check=True, capture_output=True)

    # The first run of each kind prepares caches and is not counted.
    for fn in (docker, lambda i: check(cold, i), lambda i: check(warm, i)):
        fn(1)
    rows = [("`docker run`", timed(docker, args.count)),
            ("Fereld job, new container", timed(lambda i: check(cold, i), args.count)),
            ("Fereld job, warm container", timed(lambda i: check(warm, i), args.count))]
    lines = [f"Seconds for one small Python job, {args.count} runs each, one at a time, {os.cpu_count()} CPUs", "",
             "| | Median | Fastest | Slowest |", "| --- | --- | --- | --- |"]
    lines += [f"| {name} | {statistics.median(s):.2f} | {min(s):.2f} | {max(s):.2f} |" for name, s in rows]
    text = "\n".join(lines)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
            out.write(text + "\n")


if __name__ == "__main__":
    main()
