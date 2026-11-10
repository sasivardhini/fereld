import openmodal
import time

app = openmodal.App("distributed-pipeline")

# 1. Distributed Queue & Dict
task_queue = openmodal.Queue.from_name("processing-queue")
results_dict = openmodal.Dict.from_name("metrics-store")

@app.function()
def worker_task(batch_id: int):
    # Remote function reads from Queue and writes to Dict!
    import openmodal
    import time
    
    q = openmodal.Queue.from_name("processing-queue")
    d = openmodal.Dict.from_name("metrics-store")

    item = q.get(timeout=3)
    print(f"📦 Container retrieved from distributed queue: {item}")

    processed_val = f"Processed item #{item} in batch {batch_id}"
    d[f"result_{item}"] = processed_val
    print(f"💾 Stored result in distributed Dict: result_{item}")

    return {"status": "success", "item": item, "batch_id": batch_id}

if __name__ == "__main__":
    print("1. Pushing 3 items into the OpenModal Distributed Queue...")
    task_queue.put(101)
    task_queue.put(102)
    task_queue.put(103)
    print(f"✔ Queue size: {task_queue.qsize()}")

    print("\n2. Launching remote worker to consume from queue...")
    res = worker_task.remote(batch_id=1)
    print("Worker result:", res)

    print("\n3. Verifying item saved into Distributed Dict:")
    stored_items = results_dict.to_dict()
    print("Distributed Dict content:", stored_items)

