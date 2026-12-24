# Helm chart

Runs one control plane and one Docker worker per node. This is experimental: CI installs it on a one-node kind cluster and runs a task. It needs Kubernetes 1.29 or later.

Fereld does not publish images, so build them and push them to a registry your cluster can read. From the repository root:

```sh
docker build -t registry.example.com/fereld-control-plane:1.12.0 -f deploy/docker/Dockerfile.control-plane .
docker build -t registry.example.com/fereld-worker:1.12.0 -f deploy/docker/Dockerfile.worker .
docker push registry.example.com/fereld-control-plane:1.12.0
docker push registry.example.com/fereld-worker:1.12.0
```

Create the credentials. Keep a copy of the master key outside the cluster, because stored secrets cannot be read without it.

```sh
kubectl create secret generic fereld-auth \
  --from-literal=FERELD_API_KEY="$(openssl rand -hex 32)" \
  --from-literal=FERELD_CLUSTER_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=FERELD_MASTER_KEY="$(openssl rand -hex 32)"

helm install fereld deploy/k8s/helm --wait \
  --set auth.existingSecret=fereld-auth \
  --set controlPlane.image.repository=registry.example.com/fereld-control-plane \
  --set workerDaemonSet.image.repository=registry.example.com/fereld-worker

kubectl port-forward service/fereld-control-plane 8080:8080
```

## Before you rely on it

- **Workers are privileged.** Most clusters have no Docker on their nodes, so each worker pod runs its own Docker daemon, which needs a privileged container. A task that escapes its container has root on the node. Use dedicated nodes, set `workerDaemonSet.nodeSelector`, and run only code you trust. Clusters that forbid privileged pods cannot run the workers.
- **Task images are pulled again** after a worker pod is replaced, because the daemon stores them inside the pod.
- **There is one control plane.** The database, volumes, artifacts and certificates are on one persistent volume. Back it up.
- **GPUs are not covered.** Passing a node's GPU to the daemon inside the pod is untested.

See [values.yaml](values.yaml) for all settings.
