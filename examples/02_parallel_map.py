import openmodal
import time

app = openmodal.App("batch-pipeline")

@app.function(image="python:3.10-slim")
def process_number(n: int):
    import time
    print(f"Worker processing item {n}...")
    time.sleep(1) # simulate work
    return n * n

if __name__ == "__main__":
    numbers = [10, 20, 30, 40, 50]
    print(f"Triggering parallel map across {len(numbers)} items: {numbers}...")
    start = time.time()
    results = process_number.map(numbers)
    elapsed = time.time() - start

    print("\n🎉 Parallel Results:")
    print(results)
    print(f"⏱️ Finished in {elapsed:.2f}s")
