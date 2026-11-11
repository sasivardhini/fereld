"""
Example 37: DAG Workflow Pipeline Orchestration (@app.workflow)

Demonstrates defining and executing multi-step directed acyclic graphs (DAGs)
with automatic step dependency resolution, topological ordering, intermediate
artifact piping, step retries, and workflow lifecycle recording.
"""

import time
import openmodal

app = openmodal.App("example-dag-workflows")

# Step 1: Ingestion
@app.function()
def fetch_dataset(source: str) -> dict:
    print(f"📥 [ETL Step 1] Fetching dataset from '{source}'...")
    return {
        "source": source,
        "records": [10, 20, 30, 40, 50],
        "meta": {"version": 1}
    }

# Step 2: Transformation (depends on Step 1)
@app.function()
def transform_dataset(raw_data: dict) -> dict:
    records = raw_data["records"]
    print(f"⚙️  [ETL Step 2] Transforming {len(records)} records...")
    transformed = [x * 2 for x in records]
    return {
        "source": raw_data["source"],
        "transformed_records": transformed,
        "count": len(transformed)
    }

# Step 3: Analysis / Training (depends on Step 2)
@app.function()
def analyze_features(cleaned_data: dict) -> dict:
    data = cleaned_data["transformed_records"]
    print(f"📊 [ETL Step 3] Analyzing features over {len(data)} items...")
    total = sum(data)
    mean = total / len(data) if data else 0.0
    return {
        "source": cleaned_data["source"],
        "count": cleaned_data["count"],
        "sum": total,
        "mean": mean,
        "status": "DAG_PIPELINE_SUCCESS"
    }

# Define the DAG Workflow connecting the steps
@app.workflow()
def etl_pipeline(source_url: str):
    step1 = fetch_dataset.step(source_url)
    step2 = transform_dataset.step(step1)
    step3 = analyze_features.step(step2)
    return step3

if __name__ == "__main__":
    print("=" * 70)
    print("🔄 OpenModal: DAG Workflow Pipeline Orchestration Verification")
    print("=" * 70)

    # 1. Execute the full DAG workflow
    print("\n👉 1. Triggering DAG workflow execution...")
    result = etl_pipeline.run("https://data.openmodal.local/q3_metrics.csv")
    print(f"\n✔ Final Workflow Result: {result}")

    assert isinstance(result, dict)
    assert result["status"] == "DAG_PIPELINE_SUCCESS"
    assert result["count"] == 5
    assert result["sum"] == 300  # (10*2 + 20*2 + 30*2 + 40*2 + 50*2) = 20+40+60+80+100 = 300
    assert result["mean"] == 60.0

    # 2. Verify workflow was tracked in the Control Plane database
    print("\n👉 2. Verifying workflow telemetry in Control Plane...")
    import urllib.request
    import json
    from openmodal.config import config

    req = urllib.request.Request(
        f"{config.control_plane_url}/v1/workflows",
        headers={"Authorization": f"Bearer {config.api_key}"}
    )
    with urllib.request.urlopen(req, timeout=5) as res:
        data = json.loads(res.read().decode())
        wfs = data.get("workflows", [])
        print(f"✔ Found {len(wfs)} tracked workflow(s) in Control Plane.")
        assert len(wfs) > 0
        latest = wfs[0]
        assert latest["status"] == "COMPLETED"
        assert len(latest["steps"]) >= 3
        print(f"  • Workflow: {latest['name']} [Status: {latest['status']}]")
        for s in latest["steps"]:
            print(f"    - Step: {s['step_name']} ({s['status']}, {s['duration_seconds']}s)")

    print("\n🎉 Example 37 (DAG Workflow Pipeline) PASSED successfully!")
