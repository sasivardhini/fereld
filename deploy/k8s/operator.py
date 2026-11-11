"""
OpenModal Kubernetes Operator (Controller).
Reconciles OpenModalFunction and OpenModalCluster custom resources,
managing dynamic worker Pod scheduling and GPU resource allocation on K8s.
"""
import os
import time
import json
from typing import Dict, Any, List

class OpenModalK8sOperator:
    def __init__(self, namespace: str = "openmodal-system"):
        self.namespace = namespace
        self.managed_functions: Dict[str, Dict[str, Any]] = {}

    def reconcile_function(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        """
        Translates an OpenModalFunction custom resource into a Kubernetes Pod manifest
        with nvidia.com/gpu or MPS resource limits and mounts.
        """
        app_name = spec.get("appName", "default")
        fn_name = spec.get("functionName", "fn")
        image = spec.get("image", "python:3.10-slim")
        gpu = spec.get("gpu", False)
        gpu_count = spec.get("gpuCount", 1)

        resource_limits = {"cpu": "2", "memory": "4Gi"}
        if gpu:
            resource_limits["nvidia.com/gpu"] = str(gpu_count)

        pod_manifest = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {
                "name": f"om-{app_name}-{fn_name}",
                "namespace": self.namespace,
                "labels": {
                    "app.kubernetes.io/name": "openmodal-worker",
                    "openmodal.com/app": app_name,
                    "openmodal.com/function": fn_name
                }
            },
            "spec": {
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": "worker",
                        "image": image,
                        "resources": {
                            "limits": resource_limits,
                            "requests": {"cpu": "500m", "memory": "1Gi"}
                        },
                        "env": [
                            {"name": "OPENMODAL_CONTROL_PLANE_URL", "value": "http://openmodal-control-plane:8080"}
                        ]
                    }
                ]
            }
        }
        self.managed_functions[f"{app_name}/{fn_name}"] = pod_manifest
        return {
            "status": "RECONCILED",
            "pod_name": pod_manifest["metadata"]["name"],
            "resources": resource_limits
        }

    def list_managed_functions(self) -> List[str]:
        return list(self.managed_functions.keys())
