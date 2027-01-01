# Kubernetes-Native AI Inference Platform

A local, production-inspired inference infrastructure project. The first milestone is a mock inference API, followed by containerization, Kubernetes deployment, traffic routing, Redis and observability.

## Local mock service

From this repository:

```sh
cd services/mock-inference
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

The mock runs locally without a GPU or model weights. See [the service README](services/mock-inference/README.md) for its API and failure simulation.

## Validated milestones

Local experiments on an ARM64 kind cluster (Kubernetes v1.37.0, 8 allocatable CPUs, approximately 7.75 GiB allocatable memory).

| Experiment | Observed result |
| --- | --- |
| Mock API contract tests | 7 passed (2 dependency deprecation warnings) |
| ClusterIP service discovery | 3 ready backend endpoints |
| Direct Kubernetes Service routing | 20/20 mock requests succeeded across all 3 replicas |
| Pod replacement | Deleted one pod; ReplicaSet restored 3/3 replicas with a replacement Pod IP while the Service IP remained unchanged |
| Health probes and rolling update | Startup, readiness and liveness probes configured; new ReplicaSet reached 3/3 ready, old ReplicaSet scaled to zero |
| Envoy Gateway v1.10.1 | Gateway programmed; HTTPRoute accepted and backend references resolved |
| Envoy routing | 100/100 mock requests succeeded across all 3 replicas; unmatched path returned HTTP 404 |
| Real CPU inference (standalone Docker) | Qwen2.5-0.5B-Instruct (Q4_K_M), 100 generated tokens at 39.34 tokens/s in one observed request |
| Concurrent mock baseline | 100/100 successful at concurrency 10; 750.83 requests/s; P50 11.71 ms, P95 20.61 ms, P99 32.54 ms ([raw results](docs/evidence/mock-load-100-c10.json)) |
| Real CPU inference (Kubernetes + Envoy) | 1/1 real model pod ready; both header-selected real and default mock requests returned HTTP 200; Envoy logs verified distinct backend routes |
| Real inference baseline (Kubernetes + Envoy) | 10/10 successful at concurrency 1; 0.631 requests/s and 40.363 generated tokens/wall-second; P50 1.569 s, P95 1.670 s ([raw results](docs/evidence/real-load-10-c1.json)) |
| Real inference concurrency 2 (Kubernetes + Envoy) | 10/10 successful; 0.660 requests/s and 41.935 generated tokens/wall-second; P50 2.998 s, P95 3.218 s ([raw results](docs/evidence/real-load-10-c2.json)) |

The mock routing experiments validate functionality, not maximum throughput or production-scale availability. The concurrent mock baseline is a single brief 100-request run, not sustained capacity. The standalone and routing smoke-test model timings are individual llama.cpp measurements. The real baselines measure end-to-end requests at concurrency 1 and 2; they are small, short experiments, not sustained capacity or cold-cache benchmarks.

See [milestone evidence and reproduction commands](docs/evidence/milestone-1.md) for observed counts, configuration, access logs and model provenance.

### Current status

- [x] Mock API, container, Kubernetes deployment and ClusterIP Service
- [x] Pod self-healing, health probes, resource configuration and rolling update
- [x] Envoy Gateway and HTTP routing to the mock backend
- [x] Real model smoke test in Docker
- [x] Real model deployment in Kubernetes and header-based routing through Envoy
- [ ] Weighted canary routing, Redis rate limiting and response caching
- [ ] Go reconciliation controller, autoscaling, observability and benchmarks

## Real inference deployment

See [real inference backend](services/real-inference/README.md) for the image build, Kubernetes manifests, and header-based Gateway routing. The deployment and header-based routing have been verified locally.

## Concurrent load testing

With the Envoy Service port-forward on localhost:8080, execute from the repository root:

```sh
python3 scripts/load-test.py --backend mock --requests 100 --concurrency 10 \
  --output docs/evidence/mock-load-100-c10.json
python3 scripts/load-test.py --backend real --requests 10 --concurrency 1 \
  --output docs/evidence/real-load-10-c1.json
```

The script records HTTP status counts, errors, successful-request latency percentiles, successful requests per second, observed mock backend counts, and real completion-token throughput. It writes raw per-request results plus a summary to a new JSON file (choose a different filename for each run). Each run excludes two sequential warmup requests by default and uses a fixed prompt with fresh HTTP connections. Repeated real prompts can benefit from llama.cpp's internal cache. Do not treat mock and real throughput as comparable workloads.
