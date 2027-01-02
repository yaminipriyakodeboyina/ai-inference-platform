# CPU-based autoscaling

The stable `mock-inference` Deployment has a CPU request of 100m and a limit of 500m per pod. The Horizontal Pod Autoscaler (HPA) targets average utilization of 50% of the request (50m per pod). It adjusts the Deployment replica count; the Deployment and ReplicaSet create or remove pods. The existing Service and its selector are unchanged.

| HPA setting | Value | Purpose |
| --- | --- | --- |
| Minimum | 3 | Maintain baseline availability |
| Maximum | 6 | Bound local resource use |
| Average CPU utilization target | 50% | Scale according to measured CPU relative to requests |
| Scale-up policy | At most 2 pods per 30 seconds | Bound growth; no scale-up stabilization delay |
| Scale-down policy | At most 1 pod per 30 seconds | Gradually release capacity |
| Scale-down stabilization | 60 seconds | Avoid premature removal during transient utilization drops |

## Install Metrics Server

Use the existing `kind-inference-fleet` cluster and mock deployment from the README. These commands target that cluster explicitly.

```sh
helm repo add metrics-server https://kubernetes-sigs.github.io/metrics-server/
helm repo update
helm upgrade --install metrics-server metrics-server/metrics-server \
  --version 3.13.1 --kube-context kind-inference-fleet \
  -n kube-system -f deploy/observability/metrics-server-values.yaml --wait
kubectl --context kind-inference-fleet get apiservice v1beta1.metrics.k8s.io
kubectl --context kind-inference-fleet top pods
```

The provided Helm values set `--kubelet-insecure-tls` for this disposable kind cluster only, because its kubelet serving certificates are self-signed. In production, use trusted kubelet serving certificates and retain TLS verification. Wait until resource metrics are available before continuing.

## Apply the HPA

```sh
kubectl --context kind-inference-fleet apply -f services/mock-inference/hpa.yaml
kubectl --context kind-inference-fleet get hpa
kubectl --context kind-inference-fleet describe hpa mock-inference
```

At idle, the HPA should settle at three replicas. The 50% target is relative to requested CPU, not the node's total CPU or the pod's 500m limit. Utilization can therefore exceed 100%. While the HPA owns the replica count, avoid reapplying a Deployment manifest with a fixed `replicas: 3`, which may temporarily reset its scaling decision.

## Run a controlled load experiment

The Job generates requests against the stable mock ClusterIP Service directly for 180 seconds, using 32 worker threads. This intentionally bypasses Envoy's rate limits and canary routing to isolate HPA behavior. It does not execute an LLM. The local cluster must already have the `mock-inference:v1` image loaded. Do not run the load job against production.

Terminal A (start observing before load):

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/watch-hpa.py --output "docs/evidence/mock-hpa-${RUN_ID}.json"
```

Terminal B (delete any prior completed test Job before recreating it):

```sh
kubectl --context kind-inference-fleet delete job mock-hpa-load --ignore-not-found
kubectl --context kind-inference-fleet apply -f deploy/observability/mock-hpa-load.yaml
kubectl --context kind-inference-fleet logs -f job/mock-hpa-load
```

The Job terminates automatically; the monitor records CPU, desired/current replicas and ready pods, and exits when it observes scale-up followed by full recovery, or after its bounded monitoring window. Ctrl+C also saves observations; an incomplete cycle returns a nonzero exit status. CPU metrics and HPA status can lag actual Deployment readiness. At six replicas, ongoing CPU pressure cannot increase the count further because of the maximum.

## Observed results

- [HPA evidence](evidence/mock-hpa.json): 75 observations, ready replicas **3 → 5 → 6 → 5 → 4 → 3**, peak observed utilization 386%, verified recovery.
- [Load Job evidence](evidence/mock-hpa-load.json): 398,830 HTTP 200 responses, no recorded failures, 180.01 seconds, 2,215.58 successful requests/s.

The Job completed at 05:55:27 UTC and the monitor verified full recovery at 05:58:10 UTC. The observed delay includes CPU metrics lag, stabilization and the configured scale-down rate. The throughput is a bounded local mock-service measurement, not an Envoy or real-model performance benchmark.

## Cleanup and ownership

```sh
kubectl --context kind-inference-fleet delete job mock-hpa-load --ignore-not-found
```

Keep the HPA installed for continued automatic scaling. Before experimenting with a separate controller that writes the same Deployment's replica count, remove the HPA (or use a different target) to avoid competing reconciliation loops. Removing the HPA alone does not reset the replica count.
