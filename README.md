# Kubernetes-Native AI Inference Platform

[![CI](https://github.com/yaminipriyakodeboyina/ai-inference-platform/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/yaminipriyakodeboyina/ai-inference-platform/actions/workflows/ci.yml)

A working, local inference platform serving both a quantized **Qwen LLM** and a configurable mock backend on Kubernetes. Envoy Gateway provides a single OpenAI-compatible HTTP endpoint, application-level routing, and access logs. The project explores reliability and performance engineering for AI-serving infrastructure, with reproducible tests and measured results.

**Stack:** Kubernetes · Envoy Gateway · Gateway API · Python/FastAPI · Go · llama.cpp · Redis · Docker · Helm · Prometheus · Grafana

[Monitoring guide](docs/observability.md) · [Sustained load results](#sustained-gateway-traffic) · [HTTP 503 investigation](docs/managed-demo-503.md)

## Architecture

```mermaid
flowchart TB
    Client["Client / load generator"]
    subgraph Cluster["Local Kubernetes cluster: inference-fleet"]
        subgraph Control["Control plane - desired state and discovery"]
            MD["ModelDeployment: managed-demo"]
            Go["Custom Go controller"]
            Children["Owned Deployment, Service, HTTPRoute"]
            MD -. watch .-> Go
            Go -. reconcile .-> Children
            Go -. report status .-> MD
            Routing["Gateway, HTTPRoutes, Services, EndpointSlices"]
            Children -. Service and HTTPRoute .-> Routing
            Routing -. watch .-> EG["Envoy Gateway controller"]
            Metrics["Metrics Server"] -. CPU metrics .-> HPA["HPA: 3-6 replicas"]
            HPA -. scales .-> StableDeployment["Stable mock Deployment"]
        end
        subgraph Data["Data plane - HTTP requests and Redis lookups"]
            Envoy["Envoy Proxy pool: 2 replicas"]
            RateLimit["Global rate-limit service"]
            QuotaRedis["Redis quota counters"]
            Stable["Stable mock pods: 3-6"]
            Canary["Canary mock pod: 50 ms delay"]
            Real["llama.cpp / Qwen 0.5B pod"]
            Cache["Inference cache pods: 2"]
            CacheRedis["Redis response cache"]
            RealService["Real inference ClusterIP Service"]
            Managed["Go-managed demo mock pods: 2"]
            Envoy -->|"Mock quota check"| RateLimit
            RateLimit --> QuotaRedis
            Envoy -->|"Default: 90%, allowed"| Stable
            Envoy -->|"Default: 10%, allowed"| Canary
            Envoy -->|"X-Inference-Backend: real"| Real
            Envoy -->|"X-Inference-Backend: real-cached"| Cache
            Cache <-->|Lookup and store| CacheRedis
            Cache -->|MISS or BYPASS| RealService
            RealService --> Real
            Envoy -->|"/v1/models/managed-demo/*"| Managed
        end
        subgraph Observability["Observability"]
            PM["PodMonitor: Envoy metrics targets"]
            Prom["Prometheus: 15s scrapes"]
            KSM["kube-state-metrics"]
            Kubelet["kubelet / cAdvisor"]
            Grafana["Grafana: inference dashboard"]
            PM -. discovery config .-> Prom
            Prom -. scrape .-> KSM
            Prom -. scrape .-> Kubelet
            Grafana -. PromQL queries .-> Prom
        end
        Prom -. scrape /stats/prometheus .-> Envoy
        EG -. xDS config .-> Envoy
        StableDeployment -. Kubernetes replica management .-> Stable
        Children -. Deployment and ReplicaSet manage .-> Managed
    end
    Client -->|HTTP requests via port-forward| Envoy
```

**Solid arrows** represent request traffic or synchronous Redis/rate-limit lookups. **Dashed arrows** show control-plane activity, metric collection and dashboard queries. Envoy resolves HTTPRoute backend Service references into pod endpoints; its upstream HTTP requests go directly to selected pod IPs, rather than through those Services' ClusterIPs. The cache adapter, by contrast, calls the real inference ClusterIP Service on a cache miss or bypass. The managed demo route is isolated from the original mock quota and cache policies and is local-only. The custom controller does not process customer HTTP requests. Prometheus independently scrapes both Envoy proxies and Kubernetes exporters. Grafana queries Prometheus outside the inference request path. See the [dedicated controller architecture](docs/modeldeployment-controller.md#controller-architecture) for the watch/reconciliation and serving flows.

### Implemented capabilities

- **Model serving:** Qwen2.5-0.5B-Instruct (Q4_K_M) via llama.cpp on CPU, plus an OpenAI-shaped mock API for controlled tests.
- **Kubernetes reliability:** three baseline mock replicas, one real instance, ClusterIP Services, startup/readiness/liveness probes, resource requests and limits, rolling updates, and ReplicaSet self-healing.
- **Traffic management:** Envoy Gateway with HTTPRoute matching by path and selection header, weighted 90/10 mock canary routing, zero-weight rollback without restarting the canary, and an optional Redis-backed global rate limit; access logs verify the selected upstream.
- **Response caching:** optional FastAPI gateway with exact-match, client-scoped keys, a separate Redis cache, a five-minute TTL, and fallback to inference when the cache is unavailable.
- **Autoscaling:** CPU-based Horizontal Pod Autoscaler (HPA) with Metrics Server, 3–6 stable mock replicas, bounded scale-up/down policies, and verified recovery after load.
- **Declarative model lifecycle:** Go `ModelDeployment` controller watches and reconciles owned Deployments, Services and HTTPRoutes, reports readiness, corrects drift, and handles cleanup via owner references.
- **Observability:** Prometheus scrapes both Envoy proxies, Kubernetes workload state and container resource usage; a provisioned 12-panel Grafana dashboard visualizes live gateway and workload metrics.
- **Performance engineering:** bounded concurrent load generator, raw measurements, API contract tests, and automated CI.

## Measured results

The experiments below ran on a local ARM64 kind cluster (Kubernetes v1.37.0; 8 allocatable CPUs; approximately 7.75 GiB allocatable memory).

| Experiment | Success | Throughput | P50 latency | P95 latency |
| --- | ---: | ---: | ---: | ---: |
| [Mock, 100 requests, concurrency 10](docs/evidence/mock-load-100-c10.json) | 100/100 | 750.83 req/s | 11.71 ms | 20.61 ms |
| [Real Qwen, 10 requests, concurrency 1](docs/evidence/real-load-10-c1.json) | 10/10 | 40.36 tokens/s | 1.569 s | 1.670 s |
| [Real Qwen, 10 requests, concurrency 2](docs/evidence/real-load-10-c2.json) | 10/10 | 41.94 tokens/s | 2.998 s | 3.218 s |

**Key finding:** Doubling real-model concurrency increased median latency by approximately 91% while aggregate token throughput rose only approximately 4%. This suggests a latency/throughput tradeoff, not a proven bottleneck.

Other verified behaviors include restoration of a deleted mock pod while retaining the Service IP, a successful rolling update, distribution to all three mock replicas, and successful header-selected real-model routing backed by Envoy access logs.

These are short, local experiments, not sustained capacity or production performance claims. The mock does not execute a model; its throughput is not comparable to real inference. Repeated real-model prompts may benefit from llama.cpp's internal cache.

See the [detailed experiment evidence](docs/evidence/milestone-1.md) for raw records, model provenance, reproducibility commands, limitations, and access-log samples.

### Weighted traffic and rollback

Both experiments used 500 measured mock requests, concurrency 10, and the same fixed prompt. The canary ran the same mock image with a simulated 50 ms inference delay.

| Experiment | Stable / canary requests | HTTP 200 | Throughput | P95 latency | P99 latency |
| --- | ---: | ---: | ---: | ---: | ---: |
| [90/10 canary](docs/evidence/mock-canary-90-10.json) | 451 / 49 (90.2% / 9.8%) | 500/500 | 676.00 req/s | 59.79 ms | 63.95 ms |
| [100/0 rollback](docs/evidence/mock-canary-rollback.json) | 500 / 0 | 500/500 | 904.78 req/s | 16.99 ms | 18.88 ms |

P95 latency fell approximately 72% in the rollback sample; the canary pod remained running. This demonstrates request-level traffic shifting and rollback without redeploying the backend. The measurements are brief local samples, not a sustained production benchmark or a measured rollback convergence time.

See [weighted routing and rollback](docs/canary-routing.md) for the commands and reproducibility details.

### Global request rate limiting

A Redis-backed Envoy rate-limit policy capped the default mock route at 10 requests per second. A [100-request burst at concurrency 10](docs/evidence/mock-rate-limit-100-c10.json) resulted in **20 HTTP 200 responses and 80 HTTP 429 responses**, with all allowed requests distributed across the three stable pods. The 165 ms measurement spanned a one-second UTC boundary; the result is consistent with two fixed-window quotas, not a sustained rate of 121 successful requests/s. The real-model route was excluded from the policy.

A subsequent [two-proxy controlled experiment](docs/evidence/shared-quota.json) targeted each Envoy pod directly. Both independent control windows admitted 8/8 requests. In a separate shared window, proxy A admitted 8/8; proxy B admitted 2/8 and rejected 6/8 with HTTP 429. Both proxies collectively admitted exactly 10 of 16 requests in the same measured client-clock second. This verifies shared-quota enforcement in the local two-replica cluster.

A further [per-client isolation test](docs/evidence/per-client-quota-retry.json) used a 50 req/s aggregate guardrail plus five req/s per distinct client identity. Within one measured client-clock second, Customer A received 5 allowed and 5 rejected requests across both proxies, while Customer B received its own 5 allowed and 3 rejected requests. An initial failed test exposed rate-limit service errors and fail-open behavior; the retry passed after configuring a 250 ms timeout and fail-closed enforcement. See [troubleshooting evidence](docs/evidence/per-client-initial-diagnostics.md) and [rate-limit setup and multi-proxy testing](docs/rate-limiting.md).

### Real-model response caching

A [two-request end-to-end experiment](docs/evidence/cache-manual-miss-hit.json) sent the same deterministic Qwen request via the cache route, with the same demo client identity.

| Request | Cache header | Response time |
| --- | --- | ---: |
| First | MISS | 4.308 s |
| Second | HIT | 20.11 ms |

Both requests returned HTTP 200 and identical model choices; the hit returned a fresh response ID without the original model execution timings. Observed latency was approximately 99.53% lower (214× ratio) for this pair. These are two local measurements through the same cache pod, not a throughput claim.

A separate [direct two-cache-pod experiment](docs/evidence/shared-cache.json) verified a cold MISS on pod A (4,809.01 ms), then an identical HIT on pod B (32.93 ms), a MISS for a different client, a MISS for changed generation parameters, and a subsequent HIT on pod A (5.94 ms). A [live Redis TTL check](docs/evidence/cache-ttl-check.json) returned 238 seconds remaining for the test key, consistent with its configured 300-second lifetime. After natural expiry, a [refill experiment](docs/evidence/cache-expiry.json) observed TTL −2, a MISS on pod A (2,193.45 ms), a HIT on pod B (12.92 ms), and a new 300-second TTL. See [response caching](docs/response-caching.md) for deployment, constraints, and reproducibility.

### CPU-based autoscaling

A [bounded 180-second mock load Job](docs/evidence/mock-hpa-load.json) with 32 concurrent workers completed **398,830 HTTP 200 responses**, with no recorded errors (2,215.58 requests/s). The Job targeted the stable ClusterIP Service directly, bypassing Envoy's quota and canary rules to isolate the autoscaler. The HPA target was 50% average CPU utilization relative to CPU requests, with a minimum of three and maximum of six replicas.

| Stage | UTC observation | CPU utilization | Ready replicas |
| --- | --- | ---: | ---: |
| Baseline | 05:51:48 | 6% | 3 |
| Scale up | 05:52:45 | 116% | 5 |
| Maximum reached | 05:53:16 | 386% | 6 |
| Scale down | 05:56:58 | 4% | 5 |
| Scale down | 05:57:29 | 3% | 4 |
| Baseline restored | 05:57:55 | 3% | 3 |

At 05:58:10 UTC on January 2, 2027, the HPA's current and desired counts and the Deployment's ready count all agreed on three replicas. The [75-sample monitoring record](docs/evidence/mock-hpa.json) verified scale-up and recovery. Utilization above 100% is relative to the 100m CPU request, not node capacity; 386% is approximately 386m average CPU per pod. The high utilization at six replicas shows the configured maximum constrained further scaling. These are local mock-service measurements, not gateway capacity, model throughput, or production autoscaling guarantees. See [autoscaling setup and reproduction](docs/autoscaling.md).

### Live observability: Prometheus and Grafana

During a [200-request managed-demo load test](docs/evidence/prometheus-managed-load-200-retry.json) at concurrency 10, all requests returned HTTP 200. Prometheus scraped both Envoy proxy pods successfully and independently confirmed the exact traffic volume.

| Observation | Result |
| --- | ---: |
| [Envoy scrape targets UP](docs/evidence/prometheus-envoy-baseline.json) | 2/2 |
| Listener counter before load | 3 |
| Listener counter after load | 203 |
| [Verified counter increase](docs/evidence/prometheus-envoy-load-verification.json) | **200** |
| Managed-demo backend distribution | 94 / 106 |

**Prometheus — customer-facing HTTP request count.** The counter rises by 200 after the load generator runs; admin, readiness and metrics requests are excluded by the listener filter.

![Live Prometheus request counter rising from 3 to 203](docs/images/prometheus-request-count.jpg)

**Grafana — gateway overview.** The live dashboard shows both healthy scrape targets, both available managed-demo replicas, the request burst, response status classes, histogram-based latency percentiles, and upstream traffic on the managed HTTPRoute.

![Live Grafana gateway dashboard showing 203 requests and two Envoy targets](docs/images/grafana-gateway-overview.jpg)

<details>
<summary>More live screenshots: request rate and Kubernetes resources</summary>

![Prometheus one-minute request rate during the controlled burst](docs/images/prometheus-request-rate.jpg)

![Grafana stable HPA replicas, available deployments, CPU and memory usage](docs/images/grafana-kubernetes-overview.jpg)

</details>

The client averaged 577.10 requests/s during the 0.347-second burst. Prometheus smooths that burst over a one-minute window. The port-forward sent traffic to one Envoy proxy while Prometheus scraped both. The dashboard was captured after the burst, so its current request-rate stat reads zero. See [monitoring setup, architecture and PromQL](docs/observability.md) to reproduce the dashboard and experiment.

### Sustained gateway traffic

Two 120-second runs targeted **10 requests/s** on the managed mock route. The client scheduled a request every 100 ms. If every worker was busy or a slot expired, the client skipped that request and recorded a missed slot.

| Worker limit | Scheduled | Sent | HTTP 200 | HTTP 503 | Missed slots | Client p95 | Client p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| [4 workers](docs/evidence/managed-sustained-10rps-120s.json) | 1,200 | 1,197 | 1,197 | 0 | 3 | 27.87 ms | 199.71 ms |
| [8 workers](docs/evidence/managed-sustained-10rps-120s-c8.json) | 1,200 | 1,199 | 1,198 | 1 | 1 | 25.79 ms | 285.07 ms |

Prometheus recorded the exact number sent in [run 1](docs/evidence/managed-sustained-10rps-120s-prometheus.json) and [run 2](docs/evidence/managed-sustained-10rps-120s-c8-prometheus.json) at both the HTTP listener and the upstream route. Neither run met the full schedule. [Envoy access logs](docs/evidence/managed-sustained-envoy-logs.json) confirm 2,395 HTTP 200 responses and one HTTP 503 after an upstream connection closed before the response began.

**What happened to request 564?** The last successful request and the 503 on the same upstream address pair started 5.002 seconds apart. Uvicorn's idle limit was five seconds. The [incident report](docs/managed-demo-503.md) traces the evidence and proposes a four-second Envoy idle timeout followed by a restricted retry experiment. The cause remains unconfirmed and the policy has only passed a server-side dry run.

![Grafana during the two sustained runs showing the request rate, HTTP status classes, gateway latency and upstream route](docs/images/grafana-managed-sustained.jpg)

The dashboard shows a point during the second run. Its total includes earlier traffic. The rate averages recent scrapes, and the brief dip between runs reflects a pause between tests. See [reproduction steps and findings](docs/observability.md#sustained-traffic-on-the-managed-route).

## Quick start

Prerequisites: Docker Desktop or Docker Engine, kind, kubectl, Helm, Python 3.10+, and sufficient memory for the small CPU model. Run the following from a clean clone of the repository. The default route includes the canary, so deploy both mock Services before applying the Gateway.

### 1. Create a local cluster and deploy the mock backend

```sh
kind create cluster --name inference-fleet --image kindest/node:v1.37.0
docker build -t mock-inference:v1 services/mock-inference
kind load docker-image mock-inference:v1 --name inference-fleet
kubectl --context kind-inference-fleet apply \
  -f services/mock-inference/deployment.yaml \
  -f services/mock-inference/service.yaml \
  -f services/mock-inference/canary.yaml
kubectl --context kind-inference-fleet rollout status deployment/mock-inference
kubectl --context kind-inference-fleet rollout status deployment/mock-inference-canary
```

### 2. Install and configure Envoy Gateway

```sh
helm install eg oci://docker.io/envoyproxy/gateway-helm \
  --version v1.10.1 --kube-context kind-inference-fleet \
  -n envoy-gateway-system --create-namespace --wait
kubectl --context kind-inference-fleet apply -f deploy/gateway/gateway.yaml
kubectl --context kind-inference-fleet get gateway,httproute
```

### 3. Deploy the real Qwen model

Download the [Qwen2.5-0.5B-Instruct Q4_K_M model](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF) to the local cache as documented in [model provenance](docs/evidence/milestone-1.md#5-real-cpu-inference--standalone-docker-smoke-test). The model weights are not stored in Git.

```sh
docker build -t real-inference:qwen-0.5b-v1 \
  -f services/real-inference/Dockerfile "$HOME/.cache/inference-fleet/models"
kind load docker-image real-inference:qwen-0.5b-v1 --name inference-fleet
kubectl --context kind-inference-fleet apply \
  -f services/real-inference/deployment.yaml \
  -f services/real-inference/service.yaml
kubectl --context kind-inference-fleet rollout status deployment/real-inference --timeout=5m
kubectl --context kind-inference-fleet apply -f deploy/gateway/real-inference-route.yaml
```

See [real inference setup](services/real-inference/README.md) for more details.

### 4. Send requests through Envoy

Keep this port-forward running in a separate terminal:

```sh
ENVOY_SERVICE=$(kubectl --context kind-inference-fleet get svc -n envoy-gateway-system \
  -l gateway.envoyproxy.io/owning-gateway-name=inference-gateway \
  -o jsonpath='{.items[0].metadata.name}')
kubectl --context kind-inference-fleet -n envoy-gateway-system \
  port-forward "svc/$ENVOY_SERVICE" 8080:80
```

Mock inference (default route):

```sh
curl -i http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"mock-model","messages":[{"role":"user","content":"Hello"}]}'
```

Real LLM inference (header-selected route):

```sh
curl -i http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'X-Inference-Backend: real' \
  -d '{"model":"qwen-0.5b","messages":[{"role":"user","content":"What is Kubernetes?"}],"max_tokens":64}'
```

## Tests and benchmarks

Run the mock API contract tests and load-test tool unit tests locally, from the repository root:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r services/mock-inference/requirements.txt -r services/mock-inference/requirements-dev.txt
(cd services/mock-inference && python -m pytest -q)
python -m unittest discover -s tests -v
```

CI runs the mock API, cache API, load-tool, shared-quota, cache experiment interpretation, and HPA evidence verification unit tests on Python 3.10 and 3.12 and builds and smoke-tests the mock container. The workflow also includes Go controller unit tests and a controller build. Real model weights and a Kubernetes integration environment are not required by CI.

With Envoy port-forwarding active, generate new benchmark evidence without overwriting the committed baseline files. Remove the optional mock rate-limit policy before running unrestricted mock benchmarks (see [rate-limit cleanup](docs/rate-limiting.md#cleanup)).

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/load-test.py --backend mock --requests 100 --concurrency 10 \
  --output "docs/evidence/mock-load-${RUN_ID}.json"
python3 scripts/load-test.py --backend real --requests 10 --concurrency 1 \
  --output "docs/evidence/real-load-${RUN_ID}.json"
```

The load tool records per-request latency, HTTP status, replica identity for mock requests, success rate, aggregate throughput and token counts. Warmup requests are excluded. Benchmark files use unique names to preserve previous evidence.

## Custom Go controller

The namespaced `ModelDeployment` custom resource declares a mock serving image, replica count, resources and route prefix. The Go controller reconciles an owned Deployment, Service and HTTPRoute, repairs managed configuration drift, refuses to adopt unowned objects, and reports observed generation and readiness. It targets a separate fixed-replica workload; the existing stable backend remains under its HPA. Seven fake-client unit tests cover reconciliation and status. The [initial live reconciliation](docs/evidence/controller-initial-reconciliation.json) verified all three owned resources, two ready replicas, and `Ready=True`; the [Envoy smoke request](docs/evidence/controller-route-smoke.json) verified HTTP 200 and a direct pod upstream, and the [desired replica update](docs/evidence/controller-replica-update.json) verified 2 → 3 replicas without replacing the owned Deployment, Service or HTTPRoute. The controller was then validated in the live local cluster:

| Experiment | Verified result | Evidence |
| --- | --- | --- |
| Delete owned Service | New UID and ClusterIP, same owner, selector and ports | [Service recovery](docs/evidence/controller-service-recovery.json) |
| Direct Deployment drift | Injected replica count 1; controller restored desired 3 and all three became available | [Replica drift](docs/evidence/controller-replica-drift.json) |
| Delete owned HTTPRoute | New UID, identical routing rules, accepted and resolved; HTTP 200 after recovery | [Route recovery](docs/evidence/controller-route-recovery.json) |
| Delete owned Deployment | New UID and 3/3 available replicas; Service and HTTPRoute identities unchanged | [Deployment recovery](docs/evidence/controller-deployment-recovery.json) |
| Restart controller pod | All serving resource and backend pod UIDs unchanged | [Restart idempotency](docs/evidence/controller-restart.json) |
| Delete and recreate ModelDeployment | Garbage collection removed all owned resources and pods; reapply restored two ready replicas and HTTP 200 | [Lifecycle cleanup](docs/evidence/controller-owner-cleanup.json) |

The original stable mock HPA remained active throughout. These are controlled local recovery experiments rather than measured user-facing downtime or high-availability guarantees. The custom resource currently supports fixed replicas; HPA ownership integration for controller-created workloads is a future extension. See [controller setup and verification](docs/modeldeployment-controller.md).

## Roadmap

- [x] Mock and real CPU inference, Kubernetes workloads, Services, reliability demonstrations
- [x] Envoy Gateway and header-based routing
- [x] Initial load test tooling and measured baselines
- [x] Python unit tests and mock-container CI configuration
- [x] Weighted canary routing and rollback
- [x] Redis-backed global rate limiting, verified across two Envoy proxy replicas
- [x] Per-client quota isolation across two Envoy replicas, including fail-open troubleshooting
- [x] Redis-backed response caching (end-to-end MISS/HIT verified)
- [x] Cross-cache-replica reuse, client isolation, parameter-sensitive keys, and live TTL check
- [x] Post-expiry cache refill and refreshed TTL
- [x] CPU-based HPA scale-up and scale-down, verified under sustained mock load
- [x] Custom Go reconciliation controller with live creation, drift repair, restart and ownership cleanup tests
- [x] Prometheus/Grafana live dashboard, metrics discovery and request-count verification
- [x] Paced gateway load experiment with client, Prometheus and Envoy access-log evidence

### Optional follow-ups

Neither experiment is required to [run the platform locally](#quick-start).

- **Envoy resilience.** [Test the proposed four-second idle timeout and pre-send retries](docs/managed-demo-503.md#how-to-verify-the-mitigation-later) separately on the managed mock route. The policy has passed a server-side dry run and remains undeployed.
- **Sustained Qwen inference.** Extend the [10-request baselines](#measured-results) to 100 requests per run at concurrency levels 1, 2 and 4. Compare tokens per second, p95/p99 latency, errors, CPU and memory. These longer runs are planned.

An optional portfolio demo can use the existing [Grafana dashboard and recorded results](docs/observability.md#recorded-evidence).

This is an ongoing personal infrastructure project. Planned features are not represented as completed or production experience.
