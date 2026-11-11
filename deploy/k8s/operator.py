"""
OpenModal Kubernetes Operator (Controller).
Reconciles OpenModalFunction and OpenModalCluster custom resources,
managing dynamic worker Pod scheduling and GPU resource allocation on K8s.
"""
import os
import time
import json
import shutil
import subprocess
from typing import Dict, Any, List
import yaml

class OpenModalK8sOperator:
    def __init__(self, namespace: str = "openmodal-system"):
        self.namespace = namespace
        self.managed_functions: Dict[str, Dict[str, Any]] = {}
        self.managed_hpas: Dict[str, Dict[str, Any]] = {}
        self.managed_services: Dict[str, Dict[str, Any]] = {}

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

    def reconcile_hpa(
        self,
        app_name: str,
        fn_name: str,
        min_replicas: int = 1,
        max_replicas: int = 10,
        cpu_percent: int = 75,
    ) -> Dict[str, Any]:
        hpa = {
            "apiVersion": "autoscaling/v2",
            "kind": "HorizontalPodAutoscaler",
            "metadata": {
                "name": f"om-{app_name}-{fn_name}-hpa",
                "namespace": self.namespace,
            },
            "spec": {
                "scaleTargetRef": {
                    "apiVersion": "apps/v1",
                    "kind": "Deployment",
                    "name": f"om-{app_name}-{fn_name}",
                },
                "minReplicas": min_replicas,
                "maxReplicas": max_replicas,
                "metrics": [
                    {
                        "type": "Resource",
                        "resource": {
                            "name": "cpu",
                            "target": {"type": "Utilization", "averageUtilization": cpu_percent},
                        },
                    }
                ],
            },
        }
        self.managed_hpas[f"{app_name}/{fn_name}"] = hpa
        return hpa

    def reconcile_service(self, app_name: str, fn_name: str, port: int = 8080, target_port: int = 8080) -> Dict[str, Any]:
        svc = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": f"om-{app_name}-{fn_name}-svc",
                "namespace": self.namespace,
            },
            "spec": {
                "selector": {
                    "openmodal.com/app": app_name,
                    "openmodal.com/function": fn_name,
                },
                "ports": [{"protocol": "TCP", "port": port, "targetPort": target_port}],
            },
        }
        self.managed_services[f"{app_name}/{fn_name}"] = svc
        return svc

    def to_yaml(self) -> str:
        manifests = (
            list(self.managed_functions.values())
            + list(self.managed_services.values())
            + list(self.managed_hpas.values())
        )
        return yaml.safe_dump_all(manifests, sort_keys=False)

    def apply_with_kubectl(self, dry_run: bool = True) -> Dict[str, Any]:
        kubectl_bin = shutil.which("kubectl")
        if not kubectl_bin:
            return {"ok": False, "error": "kubectl binary not found on PATH"}
        rendered = self.to_yaml()
        cmd = [kubectl_bin, "apply", "-f", "-"]
        if dry_run:
            cmd.extend(["--dry-run=client", "--validate=false"])
        proc = subprocess.run(cmd, input=rendered, capture_output=True, text=True, timeout=15)
        return {
            "ok": proc.returncode == 0,
            "dry_run": dry_run,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
