# ModelDeployment controller

The custom controller translates a higher-level model-serving configuration into owned Kubernetes resources. Its first demo uses a separate mock workload named `model-managed-demo` so the existing stable and canary routes, Redis policies and HPA remain untouched. Version `v1alpha1` starts with fixed replica counts; an autoscaling mode will be added separately so the Go controller and HPA don't fight over `Deployment.spec.replicas`.

## Controller architecture

The controller is a control-plane component that turns a declarative model-serving specification into three Kubernetes resources. It is not a proxy, an inference engine or a new cluster. The sample `managed-demo` runs the existing mock image in its own workload on the same local cluster.

### Control plane: desired state, watches and reconciliation

```mermaid
flowchart TB
    Operator["kubectl apply -f examples/modeldeployment.yaml"] --> API["Kubernetes API server"]
    API <-->|Store cluster state| ETCD["etcd"]
    subgraph objects["Kubernetes API resource objects"]
        CR["ModelDeployment: managed-demo"]
        D["Deployment: model-managed-demo"]
        S["Service: model-managed-demo"]
        R["HTTPRoute: model-managed-demo"]
        ES["EndpointSlices: ready pod addresses"]
    end
    API -. stores and serves .-> CR
    CR -. owns .-> D
    CR -. owns .-> S
    CR -. owns .-> R
    Go["Go controller: controller-runtime"] <-->|"LIST/WATCH events; resource writes; status"| API
    Go -. reconcile owned resources .-> D
    Go -. reconcile owned resources .-> S
    Go -. reconcile owned resources .-> R
    Go -. observed generation and Ready status .-> CR
    D -. desired replicas .-> DC["Deployment / ReplicaSet controllers"]
    DC -. create or replace .-> Pods["Managed mock pods"]
    S -. selector .-> Pods
    S -. endpoint discovery .-> ES
    Pods -. readiness and IPs .-> ES
    R -. Gateway and backend references .-> EG["Envoy Gateway controller"]
    ES -. discovered addresses .-> EG
    EG -. xDS over gRPC .-> Envoy["Envoy Proxy"]
```

This is a logical view of controller responsibilities: resource watches and writes occur through the Kubernetes API server, not direct calls to resource objects or etcd.

### Data plane: the actual customer request

```mermaid
flowchart LR
    C["Client"] <-->|"HTTP POST /v1/models/managed-demo/chat/completions"| E["Envoy Proxy"]
    E <-->|"HTTP /v1/chat/completions"| P1["Managed mock pod 1"]
    E <-->|"HTTP /v1/chat/completions"| P2["Managed mock pod 2"]
    G["Envoy Gateway controller"] -. xDS configuration .-> E
    H["HTTPRoute: model-managed-demo"] -. backendRefs .-> S["Service: model-managed-demo"]
    H -. watched .-> G
    S -. selector and EndpointSlices .-> G
```

The client uses the model-specific route. Envoy rewrites `/v1/models/managed-demo` to `/v1`, then load-balances each request to one ready backend pod. The Service is a logical destination and discovery mechanism, not another forwarding hop in this Envoy data path. In the [recorded smoke request](evidence/controller-route-smoke.json), the response header identified the managed mock pod and the Envoy access log showed `upstream_host: 10.244.0.25:8000`, not the Service's ClusterIP of `10.96.214.138`. Neither the custom Go controller nor the Envoy Gateway controller processes the inference HTTP request. The separate demo route does not use the original mock rate-limit policy or response cache.

### How reconciliation works

1. A developer applies the CRD once and creates a `ModelDeployment` instance. The API server validates the spec and stores the object in etcd. The CRD defines the API schema; it does not create pods by itself.
2. The controller manager authenticates in-cluster using `modeldeployment-controller` ServiceAccount credentials. Its namespace-scoped RBAC permits listing and watching model objects and creating/updating the owned Deployments, Services and HTTPRoutes. The default watch namespace is `default`.
3. `SetupWithManager()` registers `For(ModelDeployment)` and `Owns(Deployment, Service, HTTPRoute)` watches. Controller-runtime lists initial resources, opens API watches, maintains a local cache and queues reconciliation when a custom resource or its owned child changes. The controller starts these watches when the manager starts. The controller does not watch etcd directly.
4. Each `Reconcile()` reads the latest available desired state, validates CPU/memory quantities, and runs create-or-update logic for each child. A missing child is created; a changed managed field is restored; an unchanged child is not rewritten. Existing objects owned by some other resource (or unowned) are not adopted. Owner references enable Kubernetes garbage collection when the parent is intentionally deleted.
5. The controller updates the status subresource with `observedGeneration`, `readyReplicas`, and a `Ready` condition. `Ready=True` requires the Deployment to converge to its desired available/updated/ready replica count and the Envoy HTTPRoute to be accepted and resolved for its current generation.
6. An API event triggers reconciliation without waiting for a polling interval. While progressing, the controller explicitly requeues after 10 seconds (or sooner if a new watch event arrives); it rechecks ownership conflicts after 30 seconds, and controller-runtime retries transient errors with backoff. Ready resources do not explicitly schedule another periodic reconciliation in this implementation.

| Source file | Purpose |
| --- | --- |
| [`deploy/controller/modeldeployment-crd.yaml`](../deploy/controller/modeldeployment-crd.yaml) | API group, schema validation, status subresource, printer columns |
| [`examples/modeldeployment.yaml`](../examples/modeldeployment.yaml) | Declarative desired state for `managed-demo` |
| [`controller/api/v1alpha1/types.go`](../controller/api/v1alpha1/types.go) | Go representation of the custom API |
| [`controller/cmd/manager/main.go`](../controller/cmd/manager/main.go) | API connection, namespace cache, controller registration and health checks |
| [`controller/internal/controller/reconciler.go`](../controller/internal/controller/reconciler.go) | Watches, ownership guards, desired resource construction, reconciliation and status |
| [`deploy/controller/controller.yaml`](../deploy/controller/controller.yaml) | Controller Deployment, ServiceAccount, Role and RoleBinding |
| [`controller/internal/controller/reconciler_test.go`](../controller/internal/controller/reconciler_test.go) | Fake-client unit tests, including idempotency, drift, ownership and readiness |

The current controller manages fixed replicas on the isolated demo workload; the original mock Deployment is owned by the HPA for scaling. It intentionally does not download models, implement progressive canary releases, or manage autoscaling of its own children. The one-replica controller is not a highly available control plane; multi-replica leader election is a future extension.

## Step 1: register the custom API

From the repository root, with the local kind cluster running:

```sh
kubectl --context kind-inference-fleet apply --dry-run=server -f deploy/controller/modeldeployment-crd.yaml
kubectl --context kind-inference-fleet apply -f deploy/controller/modeldeployment-crd.yaml
kubectl --context kind-inference-fleet wait --for=condition=Established crd/modeldeployments.inference.example.io --timeout=60s
kubectl --context kind-inference-fleet get crd modeldeployments.inference.example.io
kubectl --context kind-inference-fleet apply -f examples/modeldeployment.yaml
kubectl --context kind-inference-fleet get modeldeployments
kubectl --context kind-inference-fleet describe modeldeployment managed-demo
```

The CRD defines a namespaced `ModelDeployment` resource in API group `inference.example.io`, version `v1alpha1`. The schema describes the model identifier, serving image, fixed replicas (1–6 for this local demo), port, route prefix, and CPU/memory settings. The route prefix is constrained to `/v1/models/<resource-name>`. The status subresource allows the controller to report observed generation, ready replicas and a Ready condition independently of user-owned spec.

Applying the sample creates a custom resource, not a Deployment, Service, HTTPRoute or Pod. Until the controller is running, the desired replica count is visible but its Ready status is empty. Registering the CRD and applying a custom resource does not change the existing inference workloads.

## Step 2: Build and deploy the Go controller

The controller-runtime-based manager watches `ModelDeployment` objects and owned Deployment, Service and HTTPRoute resources in a single namespace. It uses create-or-update reconciliation: unchanged resources are not rewritten, modifications to managed fields are corrected, and deleted children are recreated. Transient API failures are retried with backoff. Owned resource names use the prefix `model-`; a same-name object without the correct owner is not adopted. Kubernetes garbage collection removes the owned resources when the custom resource is deleted.

The `Ready` condition becomes true only when the Deployment has converged to the requested count and Envoy's HTTPRoute reports `Accepted=True` and `ResolvedRefs=True` for its current generation. This is control-plane readiness, not a proof that all live requests will succeed. The serving image is expected to listen on the declared port, expose `/healthz` and `/readyz`, and accept the OpenAI-compatible API on `/v1`; `model` is descriptive metadata, not a mechanism for downloading model weights. The demo uses a mock image and fixed replicas, and does not create an HPA. Never attach an HPA to this fixed-replica child independently; the original autoscaled stable Deployment remains separate.

Test the Go code from the repository root (Go 1.25 or newer):

```sh
(cd controller && go test -v ./...)
```

Deploy in kind with a namespace-scoped ServiceAccount, Role and RoleBinding:

```sh
docker build -t modeldeployment-controller:v1 controller
kind load docker-image modeldeployment-controller:v1 --name inference-fleet
kubectl --context kind-inference-fleet apply -f deploy/controller/controller.yaml
kubectl --context kind-inference-fleet rollout status deployment/modeldeployment-controller
kubectl --context kind-inference-fleet get modeldeployments -w
```

After the CRD and sample resource from step 1 are applied, the controller should create `deployment/model-managed-demo`, `service/model-managed-demo`, and `httproute/model-managed-demo`. No existing Deployment or route is adopted. Check:

```sh
kubectl --context kind-inference-fleet get modeldeployment managed-demo -o yaml
kubectl --context kind-inference-fleet get deployment,service,httproute model-managed-demo
kubectl --context kind-inference-fleet get pods -l app.kubernetes.io/name=model-managed-demo
kubectl --context kind-inference-fleet logs deployment/modeldeployment-controller
```

### Observed initial reconciliation

The [live-cluster evidence](evidence/controller-initial-reconciliation.json) confirms the controller created the Deployment, Service and HTTPRoute with owner references to `managed-demo`, both requested mock replicas became ready, and the custom resource reached `Ready=True` for generation 1. The existing stable mock HPA still targets `mock-inference`, not the managed demo. This verifies initial reconciliation and control-plane readiness; end-to-end traffic and drift recovery remain separate tests.

## Step 3: Verify serving, drift recovery, and lifecycle

Use the Envoy port-forward documented in the top-level README. The controller's longer `/v1/models/managed-demo` route rewrites that prefix to `/v1` before forwarding to the mock service. The separate demo route is not subject to the existing mock route's rate limit; it is local-only and not intended for public traffic.

```sh
curl -i http://localhost:8080/v1/models/managed-demo/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"mock-model","messages":[{"role":"user","content":"Hello"}]}'
```

Modify the desired replica count on the **custom resource**, not its child Deployment:

```sh
kubectl --context kind-inference-fleet patch modeldeployment managed-demo \
  --type=merge -p '{"spec":{"replicas":3}}'
kubectl --context kind-inference-fleet get modeldeployment managed-demo -w
```

The [route smoke test](evidence/controller-route-smoke.json) confirmed HTTP 200 and Envoy directly forwarded to a managed pod. The [replica update](evidence/controller-replica-update.json) confirmed the custom resource and owning Deployment converged from two to three ready replicas without replacing the Deployment, Service or HTTPRoute.

After observing readiness, test restoration of the owned demo Service only. The script verifies the Service is controlled by `managed-demo`, deletes it, polls for a replacement and records evidence: the new Service UID must differ from the original, with matching owner, selector and ports. It does not measure customer traffic downtime.

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/test-controller-service-recovery.py \
  --output "docs/evidence/controller-service-recovery-${RUN_ID}.json"
```

Reapply `examples/modeldeployment.yaml` to restore two replicas. To test lifecycle cleanup, delete the demo CR and verify its children disappear. Do not delete the CRD until after completing the demo: removing it also removes all instances of the custom resource.

```sh
kubectl --context kind-inference-fleet delete -f examples/modeldeployment.yaml
kubectl --context kind-inference-fleet get deployment,service,httproute model-managed-demo
```

Applying the sample again recreates the workload. The controller runs one replica for this local demo; multi-replica leader election and HPA mode are future extensions. The seven Go unit tests use a fake Kubernetes client, and the controlled live-cluster tests below verify integration separately.

## Observed recovery and lifecycle results

These tests ran exclusively against the dedicated `model-managed-demo` workload. The stable `mock-inference` HPA remained active and separate.

| Test | Result | Evidence |
| --- | --- | --- |
| Service deletion | Recreated with new UID and ClusterIP, matching owner/ports/selector | [JSON](evidence/controller-service-recovery.json) |
| Replica drift | Deployment patched directly to 1; controller restored spec to 3, followed by all three replicas available | [JSON](evidence/controller-replica-drift.json) |
| HTTPRoute deletion | New UID; original spec and current accepted/resolved status; HTTP 200 after restoration | [JSON](evidence/controller-route-recovery.json) |
| Deployment deletion | New UID, 3 available replicas; original Service/HTTPRoute UIDs preserved | [JSON](evidence/controller-deployment-recovery.json) |
| Controller pod restart | New controller pod; existing owned objects and backend pod UIDs unchanged | [JSON](evidence/controller-restart.json) |
| Custom resource deletion | All owned objects and serving pods removed; reapplying original example restored two ready replicas and HTTP 200 | [JSON](evidence/controller-owner-cleanup.json) |

For manual reproduction, ensure `managed-demo` is Ready and only test this separate demo workload. The following intentionally disruptive commands are for this local experiment, not the original mock/real services. Wait for reconciliation and check the resources after each one before proceeding.

```sh
kubectl --context kind-inference-fleet patch deployment model-managed-demo \
  --type=merge -p '{"spec":{"replicas":1}}'
kubectl --context kind-inference-fleet get deployment model-managed-demo -w
```

The controller restores the Deployment's replica count to the number in `ModelDeployment.spec.replicas`. The available pod count may briefly lag behind the desired count.

```sh
kubectl --context kind-inference-fleet delete httproute model-managed-demo
kubectl --context kind-inference-fleet get httproute model-managed-demo
kubectl --context kind-inference-fleet delete deployment model-managed-demo
kubectl --context kind-inference-fleet rollout status deployment/model-managed-demo --timeout=60s
```

Verify controller restart using the single controller pod (not a serving pod):

```sh
kubectl --context kind-inference-fleet get pods -l app=modeldeployment-controller
kubectl --context kind-inference-fleet delete pod -l app=modeldeployment-controller
kubectl --context kind-inference-fleet rollout status deployment/modeldeployment-controller
```

Before and after restart, inspect resource and backend Pod UIDs to verify identities did not change. The observed JSON timings record local API/polling observations, not request-level interruption duration. No zero-downtime guarantee is implied.
