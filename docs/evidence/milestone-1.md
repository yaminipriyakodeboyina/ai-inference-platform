# Milestone 1 — local inference infrastructure evidence

**Experiment date:** December 31, 2026 (Pacific time).

**Environment:** Local Mac (ARM64), kind, Kubernetes v1.37.0, one control-plane node (8 allocatable CPUs, 8,124,712 KiB allocatable memory), Envoy Gateway v1.10.1, Python/FastAPI mock, llama.cpp build b13849.

## 1. Mock API and container

- Local API contract tests: `7 passed, 2 warnings in 0.24s`. The warnings were dependency deprecation warnings from OpenTelemetry and Starlette.
- Built and loaded `mock-inference:v1` into the kind node.
- Image ID: `sha256:f15cb1a8837d2e1c6b09953544691b68975e6068e827d0d121f03f682cad0539`.

Reproduce from the repository root:

```sh
cd services/mock-inference
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
docker build -t mock-inference:v1 .
kind load docker-image mock-inference:v1 --name inference-fleet
kubectl apply -f deployment.yaml -f service.yaml
kubectl rollout status deployment/mock-inference
kubectl get pods -o wide
kubectl get endpointslices -l kubernetes.io/service-name=mock-inference
```

The cluster must already exist (`kind create cluster --name inference-fleet`).

## 2. Kubernetes Service routing and pod replacement

Initial endpoint discovery: three Pod IPs, `10.244.0.5`, `10.244.0.6` and `10.244.0.7`. The Service ClusterIP was `10.96.238.31`.

Twenty sequential HTTP POST requests from inside the cluster, with one new HTTP connection per request:

| Original backend suffix | Successful requests | Share |
| --- | ---: | ---: |
| mhg5q | 9 | 45% |
| gjd7r | 7 | 35% |
| cnfm9 | 4 | 20% |
| Total | 20 | 100% |

A manual deletion removed the pod ending in `mhg5q` (`10.244.0.5`). An independent cluster status check later found three running replicas, including a replacement pod ending in `5bpzd` (`10.244.0.8`); both remaining original replicas were running. The Service ClusterIP stayed the same.

This demonstrates ReplicaSet reconciliation and stable service discovery. Request errors during termination and time to recovery were not measured, so this is not a zero-downtime or measured recovery-time claim.

## 3. Health probes and rolling update

The Deployment was updated with startup and liveness probes on `/healthz`, readiness on `/readyz`, CPU requests/limits of 100m/500m and memory requests/limits of 128Mi/256Mi per container. These resource values are initial estimates, not measured optimization results.

The rollout completed successfully:

```text
deployment "mock-inference" successfully rolled out

NAME                        DESIRED   CURRENT   READY
mock-inference-7c58bfc9f4   0         0         0
mock-inference-868f788b9d   3         3         3
```

All three new pods reported Running, 1/1 ready and zero restarts. This verifies the healthy-path rollout; deliberate probe failures and live-traffic rollout error rates remain untested.

## 4. Envoy Gateway

From the repository root:

```sh
helm install eg oci://docker.io/envoyproxy/gateway-helm \
  --version v1.10.1 -n envoy-gateway-system --create-namespace
kubectl apply -f deploy/gateway/gateway.yaml
kubectl get gatewayclass
kubectl get gateway
kubectl get httproute mock-inference -o yaml
kubectl get pods -n envoy-gateway-system
```

Observed Gateway address: `10.96.57.246`; `Programmed=True`; HTTPRoute `Accepted=True` and `ResolvedRefs=True`. The proxy Service is a ClusterIP, not a public endpoint.

Port-forward from the Mac:

```sh
ENVOY_SERVICE=$(kubectl get svc -n envoy-gateway-system \
  -l gateway.envoyproxy.io/owning-gateway-namespace=default,gateway.envoyproxy.io/owning-gateway-name=inference-gateway \
  -o jsonpath='{.items[0].metadata.name}')
kubectl port-forward -n envoy-gateway-system "svc/$ENVOY_SERVICE" 8080:80
```

In another terminal:

```sh
curl -i http://localhost:8080/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"mock-model","messages":[{"role":"user","content":"Hello"}]}'
```

Selected fields from the corresponding Envoy access log (actual request):

```json
{
  ":authority": "localhost:8080",
  "user-agent": "curl/7.71.1",
  "method": "POST",
  "x-envoy-origin-path": "/v1/chat/completions",
  "response_code": 200,
  "response_code_details": "via_upstream",
  "route_name": "httproute/default/mock-inference/rule/0/match/0/*",
  "upstream_host": "10.244.0.11:8000"
}
```

This establishes that the request traversed Envoy and was forwarded to a backend pod. The `server: uvicorn` response header came from the backend and does not imply an Envoy bypass.

### 100-request routing experiment

| Updated backend suffix | Successful requests | Share |
| --- | ---: | ---: |
| k5pmd | 39 | 39% |
| dm28b | 36 | 36% |
| njm7j | 25 | 25% |
| Total | 100 | 100% |

The sample demonstrates routing to all three replicas, not an exact load-balancing distribution or throughput limit. An unmatched request to `/healthz` through Envoy returned HTTP 404 (`route_not_found`), as the HTTPRoute matches only `/v1`.

Reproduce the sequential experiment inside the cluster:

```sh
ENVOY_SERVICE=$(kubectl get svc -n envoy-gateway-system \
  -l gateway.envoyproxy.io/owning-gateway-namespace=default,gateway.envoyproxy.io/owning-gateway-name=inference-gateway \
  -o jsonpath='{.items[0].metadata.name}')
kubectl exec -i deploy/mock-inference -- python - "$ENVOY_SERVICE" <<'PY'
import json
import sys
import urllib.request
from collections import Counter

host = f"http://{sys.argv[1]}.envoy-gateway-system.svc.cluster.local"
counts = Counter()
for _ in range(100):
    request = urllib.request.Request(
        host + "/v1/chat/completions",
        data=json.dumps({
            "model": "mock-model",
            "messages": [{"role": "user", "content": "Hello"}],
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            counts[response.headers.get("X-Mock-Backend", "missing header")] += 1
    except Exception as exc:
        counts[f"error: {exc}"] += 1

print(dict(counts))
PY
```

## 5. Real CPU inference — standalone Docker smoke test

- Model: [Qwen2.5-0.5B-Instruct-GGUF](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF), Q4_K_M, Apache-2.0.
- Model artifact: `qwen.gguf` (approximately 491 MB decimal); kept outside the repository.
- SHA-256: `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db`.
- Runtime: `ghcr.io/ggml-org/llama.cpp:server-b13849`; reported system fingerprint `b13849-43f93ee8f`.
- Configuration: 4 CPU threads, context size 2048, max generated tokens 100.
- Request: `What is Kubernetes?`; real model alias `qwen-0.5b`.
- Response: generated 100 completion tokens; finish reason `length` (token limit reached).

Selected server-reported measurements from the one successful request:

| Metric | Observed |
| --- | ---: |
| Prompt tokens | 33 |
| Completion tokens | 100 |
| Total tokens | 133 |
| Prompt processing time | 420.335 ms |
| Token generation time | 2,516.274 ms |
| Prompt processing speed | 78.51 tokens/s |
| Generation speed | 39.34 tokens/s |

These are llama.cpp internal timing values for one request, not measured end-to-end latency, P95, or a concurrent-load benchmark. The response validates model execution; model-answer correctness was not evaluated. Real inference was accessed directly in Docker, not through Kubernetes or Envoy.

Reproduce:

```sh
mkdir -p "$HOME/.cache/inference-fleet/models"
curl -fL \
  https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf \
  -o "$HOME/.cache/inference-fleet/models/qwen.gguf"
shasum -a 256 "$HOME/.cache/inference-fleet/models/qwen.gguf"

docker run --rm --name real-inference \
  -p 127.0.0.1:8081:8080 \
  -v "$HOME/.cache/inference-fleet/models:/models:ro" \
  ghcr.io/ggml-org/llama.cpp:server-b13849 \
  -m /models/qwen.gguf --alias qwen-0.5b \
  --host 0.0.0.0 --port 8080 -c 2048 -t 4
```

From a separate terminal:

```sh
curl http://localhost:8081/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen-0.5b","messages":[{"role":"user","content":"What is Kubernetes?"}],"max_tokens":100}'
```

Next evidence to record: a concurrent-load baseline, probe failure behavior, and measured pod recovery under traffic.


## 6. Real inference in Kubernetes and header-based Envoy routing

Built a local model image, `real-inference:qwen-0.5b-v1`, with the same pinned llama.cpp runtime and checked model artifact documented above. The model weights are not committed to the repository. Configured one Qwen replica with a private ClusterIP Service and startup, readiness and liveness probes on `/health`.

Observed Deployment: one real inference pod Running, 1/1 ready, zero restarts, IP `10.244.0.15`. Three mock replicas remained Running and ready. The real Service EndpointSlice contained `10.244.0.15:8080`. A direct in-cluster request to `real-inference:8080/health` returned HTTP 200; a direct completion request returned HTTP 200 and 32 generated tokens.

Both HTTPRoutes reported `Accepted=True` and `ResolvedRefs=True`. Two sequential smoke tests sent requests to the same Envoy Service endpoint:

| Request | Selected backend | HTTP status | Response |
| --- | --- | ---: | --- |
| Default (no selection header) | mock-inference | 200 | Mock response; no model executed |
| `X-Inference-Backend: real` | real-inference | 200 | Qwen generated 64 tokens (`finish_reason: length`) |

Selected actual Envoy access-log fields confirmed distinct upstreams:

```json
{"user-agent":"inference-fleet-route-smoke-mock","method":"POST","x-envoy-origin-path":"/v1/chat/completions","response_code":200,"response_code_details":"via_upstream","route_name":"httproute/default/mock-inference/rule/0/match/0/*","upstream_host":"10.244.0.10:8000"}
{"user-agent":"inference-fleet-route-smoke-real","method":"POST","x-envoy-origin-path":"/v1/chat/completions","response_code":200,"response_code_details":"via_upstream","route_name":"httproute/default/real-inference/rule/0/match/0/*","upstream_host":"10.244.0.15:8080"}
```

For the real-model request, llama.cpp reported 33 prompt tokens (26 internally cached), 64 generation tokens, 1,731.174 ms generation time, and 36.39 generated tokens/s. This is an individual server-reported measurement with prior prompt-cache state, not a cold-cache, Redis-cache, concurrency, or end-to-end benchmark. It does not establish answer correctness.

Reproduction: follow [real inference deployment instructions](../../services/real-inference/README.md), then send the same API request with and without the selection header. Verify the matching routes and upstream hosts with the Envoy access logs.

This completes functional verification of real inference through Kubernetes and Envoy.

## 7. Concurrent load-test tooling smoke test

Created `scripts/load-test.py` and compiled it successfully. A small in-cluster test through the Envoy Service (6 measured mock requests, concurrency 2, one excluded warmup) returned six HTTP 200 responses with no errors, distributed across the three replicas (3, 2, and 1 requests). This confirms the tool works; the sample is too small to characterize throughput or tail latency. The first documented baseline should use the reproducible commands in the repository README.


## 8. First concurrent mock baseline

Raw 100-request evidence: [mock-load-100-c10.json](mock-load-100-c10.json).

From the Mac through the Envoy Service port-forward: concurrency 10, two excluded sequential warmup requests, fresh HTTP connections, 30-second timeout, three ready mock replicas, fixed prompt, no injected latency or errors.

| Metric | Observed |
| --- | ---: |
| Successful requests | 100/100 |
| Error rate | 0% |
| Measured run duration | 0.133 s |
| Successful requests/s | 750.831 |
| P50 latency | 11.711 ms |
| P95 latency | 20.613 ms |
| P99 latency | 32.535 ms |
| Request distribution (dm28b / njm7j / k5pmd) | 35 / 31 / 34 |

Raw result file verified to contain exactly 100 successful per-request records. This is a short local synthetic mock experiment with no model execution; it does not establish sustained capacity, production performance, or real-inference throughput. The P99 is a nearest-rank estimate from only 100 samples.


## 9. First real inference baseline

Raw result: [real-load-10-c1.json](real-load-10-c1.json). Mac client through Envoy port-forward to one CPU-backed Qwen replica. Ten measured sequential requests, concurrency 1, two excluded warmup requests, repeated fixed prompt, maximum 64 generated tokens per request, fresh HTTP connections and 30-second timeout.

| Metric | Observed |
| --- | ---: |
| Successful requests | 10/10 |
| Error rate | 0% |
| Total run duration | 15.856 s |
| Successful requests/s | 0.631 |
| P50 end-to-end latency | 1,569.486 ms |
| P95 end-to-end latency | 1,669.540 ms |
| P99 end-to-end latency | 1,669.540 ms |
| Generated tokens | 640 |
| Completion tokens per wall-clock second | 40.363 |

Verified all ten raw request records and the sum of 640 completion tokens. P95 and P99 both select the highest observed latency for this ten-sample nearest-rank estimate; larger samples are needed to characterize tail latency. The repeated prompt may benefit from model-internal prompt caching. Token throughput is an aggregate over wall-clock test duration, not the llama.cpp internal generation-time-only metric and not a Redis cache result. This baseline is not comparable to the mock endpoint's throughput.


## 10. Real inference concurrency 2 comparison

Raw results: [real-load-10-c1.json](real-load-10-c1.json) and [real-load-10-c2.json](real-load-10-c2.json).

The second test increased concurrency from 1 to 2 while retaining ten requests, two warmup requests, the same fixed prompt, maximum 64 output tokens, one CPU-backed Qwen replica and the same Envoy route.

| Metric | Concurrency 1 | Concurrency 2 |
| --- | ---: | ---: |
| Successful requests | 10/10 | 10/10 |
| Duration | 15.856 s | 15.142 s |
| Successful requests/s | 0.631 | 0.660 |
| P50 latency | 1,569.486 ms | 2,998.444 ms |
| P95 latency | 1,669.540 ms | 3,218.170 ms |
| P99 latency | 1,669.540 ms | 3,218.170 ms |
| Generated tokens | 640 | 635 |
| Completion tokens per wall-clock second | 40.363 | 41.935 |

The modest observed throughput increase (approximately 4.6% request rate and 3.9% token rate) came with roughly 91% higher median latency. The tests suggest a throughput/latency tradeoff on this configuration; they do not identify the precise bottleneck because CPU utilization, queuing, scheduling, and cache behavior were not separately instrumented. Generated token counts also differ slightly, and each sample contains only ten measured requests. Run larger, repeated experiments before drawing capacity conclusions.
