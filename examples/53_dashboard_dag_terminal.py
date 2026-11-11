"""
Example 53: Dashboard Visual DAG Graph & Web Terminal Console.
Demonstrates multi-step DAG workflow execution with visual step graph tracking,
in-browser interactive terminal console, and live unified dashboard telemetry.
"""
import time
import json
import urllib.request
import openmodal

app = openmodal.App(name="dag-visual-app")

@app.function()
def extract_dataset(size: int):
    print(f"Extracting dataset of size {size}...")
    return [i for i in range(size)]

@app.function()
def transform_features(records: list):
    print(f"Transforming {len(records)} feature rows...")
    return sum(records)

@app.function()
def train_linear_model(total: int):
    print(f"Training model on aggregated metric: {total}...")
    return {"r2_score": 0.985, "sample_sum": total}

@app.workflow()
def ml_etl_dag(size: int):
    data = extract_dataset.step(size)
    features = transform_features.step(data)
    model = train_linear_model.step(features)
    return model

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 53: Dashboard Visual DAG Graph & Web Console")
    print("=" * 70)

    base_url = "http://localhost:8080"

    # 1. Execute Multi-Step DAG Workflow
    print("\n1. Executing multi-step ML ETL DAG pipeline...")
    result = ml_etl_dag.run(10)
    print(f"✔ Pipeline Result: {result}")
    assert result["r2_score"] == 0.985
    assert result["sample_sum"] == 45

    # 2. Inspect Dashboard Status API (/api/status)
    print("\n2. Verifying dashboard status API telemetry and DAG steps graph...")
    status_req = urllib.request.Request(
        f"{base_url}/api/status",
        headers={"Authorization": f"Bearer {openmodal.config.api_key}"}
    )
    with urllib.request.urlopen(status_req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        print(f"✔ Active Workers: {data['total_workers']}")
        print(f"✔ Total Workflows: {data['total_workflows']}")
        print(f"✔ Total Sandboxes: {data['total_sandboxes']}")
        print(f"✔ Total LoRA Adapters: {data['total_loras']}")
        print(f"✔ Total Custom Domains: {data['total_domains']}")

        assert data["total_workflows"] >= 1
        last_wf = data["workflows"][0]
        step_names = [s["step_name"] for s in last_wf["steps"]]
        print(f"✔ Visual DAG Steps Graph: {' ➔ '.join(step_names)}")
        assert "extract_dataset" in step_names
        assert "transform_features" in step_names
        assert "train_linear_model" in step_names

    # 3. Verify HTML Dashboard UI and Web Shell
    print("\n3. Verifying Dashboard UI HTML endpoint (/dashboard)...")
    ui_req = urllib.request.Request(f"{base_url}/dashboard")
    with urllib.request.urlopen(ui_req, timeout=10) as resp:
        html = resp.read().decode("utf-8")
        assert resp.status == 200
        assert "v1.6.0" in html
        assert "In-Browser Interactive Remote Shell" in html
        assert "Programmatic Agentic Sandboxes" in html
        assert "Custom Vanity Domains" in html
        assert "Multi-Tenant Dynamic LoRA Adapters" in html
        print("✔ Dashboard UI v1.6.0 validated with DAG graph and web console!")

    print("=" * 70)
    print("🎉 Example 53 passed successfully!\n")

if __name__ == "__main__":
    main()
