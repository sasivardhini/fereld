"""
Example 32: Distributed Multi-Worker Training (workers=N / distributed=True)

Demonstrates coordinating multiple worker nodes or container ranks for
data-parallel model training, PyTorch DDP coordination, or distributed parameter averaging.
"""

import os
import openmodal

app = openmodal.App("example-distributed-training")

# Function coordinates 2 worker nodes simultaneously with auto-injected RANK & WORLD_SIZE
@app.function(workers=2)
def distributed_trainer(epoch: int, base_learning_rate: float):
    import os
    import time
    import platform

    rank = int(os.environ.get("RANK", "0"))
    world_size = int(os.environ.get("WORLD_SIZE", "1"))
    master_addr = os.environ.get("MASTER_ADDR", "localhost")
    master_port = os.environ.get("MASTER_PORT", "29500")

    print(f"🔥 [Worker Rank {rank}/{world_size}] Booted on {platform.node()}")
    print(f"   • Rendezvous Address: {master_addr}:{master_port}")
    print(f"   • Training epoch {epoch} with lr={base_learning_rate}...")

    # Simulate local data shard computation
    shard_size = 5000
    local_loss = 0.45 / (rank + 1)
    time.sleep(0.5)

    return {
        "rank": rank,
        "world_size": world_size,
        "epoch": epoch,
        "shard_samples": shard_size,
        "loss": round(local_loss, 4),
        "status": "ALL_REDUCE_SYNC_SUCCESS"
    }

if __name__ == "__main__":
    print("=" * 70)
    print("🌐 OpenModal: Multi-Worker Distributed Coordination")
    print("=" * 70)

    print("👉 Launching coordinated 2-worker distributed training...")
    results = distributed_trainer.remote(epoch=1, base_learning_rate=0.001)

    print("\n✔ Coordinated Distributed Execution Results:")
    assert isinstance(results, list)
    assert len(results) == 2

    ranks = [r["rank"] for r in results]
    print(f"  • Detected Ranks: {sorted(ranks)}")
    assert 0 in ranks and 1 in ranks

    for res in results:
        print(f"  • Rank {res['rank']}: loss={res['loss']}, status={res['status']}")
        assert res["world_size"] == 2
        assert res["status"] == "ALL_REDUCE_SYNC_SUCCESS"

    print("\n🎉 Example 32 (Distributed Multi-Worker) PASSED successfully!")
