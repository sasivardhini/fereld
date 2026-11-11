"""
Example 48: Kubernetes (K8s) Operator & Helm Chart Integration.
Demonstrates reconciliation of OpenModalFunction Custom Resource Definitions (CRDs)
into production Kubernetes Pod specs with GPU device limits and control plane orchestration.
"""
import os
import sys
import yaml

repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from deploy.k8s.operator import OpenModalK8sOperator

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 48: Kubernetes (K8s) Operator & Helm Integration")
    print("=" * 70)

    # 1. Verify CRD Definitions and Helm Configuration Files
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    crd_path = os.path.join(repo_root, "deploy", "k8s", "crds", "openmodal_crd.yaml")
    helm_chart_path = os.path.join(repo_root, "deploy", "k8s", "helm", "Chart.yaml")
    helm_values_path = os.path.join(repo_root, "deploy", "k8s", "helm", "values.yaml")

    print(f"1. Validating CRD and Helm files on disk...")
    assert os.path.exists(crd_path), f"CRD file missing at {crd_path}"
    assert os.path.exists(helm_chart_path), f"Helm Chart missing at {helm_chart_path}"
    assert os.path.exists(helm_values_path), f"Helm Values missing at {helm_values_path}"

    with open(helm_chart_path, "r") as f:
        chart_data = yaml.safe_load(f)
        print(f"✔ Helm Chart: {chart_data['name']} (v{chart_data['version']}) - {chart_data['description']}")
        assert chart_data["name"] == "openmodal"
        assert chart_data["version"] == "1.5.0"

    with open(helm_values_path, "r") as f:
        values_data = yaml.safe_load(f)
        print(f"✔ Helm Configured Control Plane Replicas: {values_data['controlPlane']['replicaCount']}")
        print(f"✔ Helm GPU Worker NodeSelector: {values_data['workerDaemonSet']['nodeSelector']}")
        assert values_data["controlPlane"]["service"]["port"] == 8080

    # 2. Test Kubernetes Operator CRD Reconciliation
    print("\n2. Initializing OpenModal K8s Operator in 'openmodal-system' namespace...")
    operator = OpenModalK8sOperator(namespace="openmodal-system")

    # Reconcile GPU Function
    print("\n3. Reconciling GPU Function CRD: 'sdxl-inference' (2x NVIDIA A100 GPUs)...")
    gpu_spec = {
        "appName": "sdxl-inference",
        "functionName": "generate",
        "image": "openmodal/diffusers:latest",
        "gpu": True,
        "gpuCount": 2
    }
    gpu_result = operator.reconcile_function(gpu_spec)
    print(f"✔ Reconciliation Result: {gpu_result}")
    assert gpu_result["status"] == "RECONCILED"
    assert gpu_result["resources"]["nvidia.com/gpu"] == "2"

    # Reconcile CPU Function
    print("\n4. Reconciling CPU Function CRD: 'data-processing'...")
    cpu_spec = {
        "appName": "data-processing",
        "functionName": "etl_pipeline",
        "image": "python:3.10-slim",
        "gpu": False
    }
    cpu_result = operator.reconcile_function(cpu_spec)
    print(f"✔ Reconciliation Result: {cpu_result}")
    assert cpu_result["status"] == "RECONCILED"
    assert "nvidia.com/gpu" not in cpu_result["resources"]

    # 5. Verify Generated Pod Manifests
    print("\n5. Inspecting synthesized Kubernetes Pod manifests...")
    managed = operator.list_managed_functions()
    print(f"✔ Operator Managed Functions: {managed}")
    assert "sdxl-inference/generate" in managed
    assert "data-processing/etl_pipeline" in managed

    gpu_pod = operator.managed_functions["sdxl-inference/generate"]
    print(f"✔ Pod Name: {gpu_pod['metadata']['name']}")
    print(f"✔ Namespace: {gpu_pod['metadata']['namespace']}")
    print(f"✔ Container Image: {gpu_pod['spec']['containers'][0]['image']}")
    print(f"✔ Container GPU Limits: {gpu_pod['spec']['containers'][0]['resources']['limits']}")
    assert gpu_pod["metadata"]["labels"]["openmodal.com/app"] == "sdxl-inference"
    assert gpu_pod["spec"]["containers"][0]["resources"]["limits"]["nvidia.com/gpu"] == "2"

    print("=" * 70)
    print("🎉 Example 48 passed successfully!\n")

if __name__ == "__main__":
    main()
