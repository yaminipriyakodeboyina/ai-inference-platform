# Kubernetes-Native AI Inference Platform

[![CI](https://github.com/yaminipriyakodeboyina/ai-inference-platform/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/yaminipriyakodeboyina/ai-inference-platform/actions/workflows/ci.yml)

A working, local inference platform serving both a quantized **Qwen LLM** and a configurable mock backend on Kubernetes. Envoy Gateway provides a single OpenAI-compatible HTTP endpoint, application-level routing, and access logs. The project explores reliability and performance engineering for AI-serving infrastructure, with reproducible tests and measured results.

**Stack:** Kubernetes · Envoy Gateway · Gateway API · Python/FastAPI · llama.cpp · Docker · Helm

## Architecture

```mermaid
flowchart TD
    Client["Client / load generator"] -->|HTTP POST /v1/chat/completions| Envoy["Envoy Proxy - data plane"]

    subgraph Cluster["Local Kubernetes cluster"]
        Controller["Envoy Gateway controller"]
        Route["Gateway API HTTPRoutes"]
        Route --> Controller
        Controller -. configures .-> Envoy
        Envoy -->|Default request| MockService["Mock Service"]
        Envoy -->|X-Inference-Backend: real| RealService["Real inference Service"]
        MockService --> M1["Mock replica 1"]
        MockService --> M2["Mock replica 2"]
        MockService --> M3["Mock replica 3"]
        RealService --> R1["llama.cpp / Qwen 0.5B"]
    end
```

Service references let Envoy discover ready endpoints; it forwards requests directly to the selected backend pods. The controller manages proxy configuration, while the proxy handles traffic.

### Implemented capabilities

- **Model serving:** Qwen2.5-0.5B-Instruct (Q4_K_M) via llama.cpp on CPU, plus an OpenAI-shaped mock API for controlled tests.
- **Kubernetes reliability:** three mock replicas, one real instance, ClusterIP Services, startup/readiness/liveness probes, resource requests and limits, rolling updates, and ReplicaSet self-healing.
- **Traffic management:** Envoy Gateway with HTTPRoute matching by path and selection header; access logs verify the selected upstream.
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

## Quick start

Prerequisites: Docker Desktop or Docker Engine, kind, kubectl, Helm, Python 3.10+, and sufficient memory for the small CPU model. Run the following from a clean clone of the MVP.

### 1. Create a local cluster and deploy the mock backend

```sh
kind create cluster --name inference-fleet --image kindest/node:v1.37.0
docker build -t mock-inference:v1 services/mock-inference
kind load docker-image mock-inference:v1 --name inference-fleet
kubectl --context kind-inference-fleet apply \
  -f services/mock-inference/deployment.yaml \
  -f services/mock-inference/service.yaml
kubectl --context kind-inference-fleet rollout status deployment/mock-inference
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

CI runs the tests on Python 3.10 and 3.12 and builds and smoke-tests the mock container. Real model weights and a Kubernetes integration environment are not required by CI.

With Envoy port-forwarding active, generate new benchmark evidence without overwriting the committed baseline files:

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/load-test.py --backend mock --requests 100 --concurrency 10 \
  --output "docs/evidence/mock-load-${RUN_ID}.json"
python3 scripts/load-test.py --backend real --requests 10 --concurrency 1 \
  --output "docs/evidence/real-load-${RUN_ID}.json"
```

The load tool records per-request latency, HTTP status, replica identity for mock requests, success rate, aggregate throughput and token counts. Warmup requests are excluded. Benchmark files use unique names to preserve previous evidence.

## Roadmap

- [x] Mock and real CPU inference, Kubernetes workloads, Services, reliability demonstrations
- [x] Envoy Gateway and header-based routing
- [x] Initial load test tooling and measured baselines
- [x] Python unit tests and mock-container CI configuration
- [ ] Weighted canary routing and rollback
- [ ] Redis-backed global rate limiting and response caching
- [ ] Go reconciliation controller and autoscaling
- [ ] Prometheus/Grafana dashboards, sustained load tests and demo

This is an ongoing personal infrastructure project. Planned features are not represented as completed or production experience.
