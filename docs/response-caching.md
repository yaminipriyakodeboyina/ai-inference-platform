# Redis-backed response caching

The optional `real-cached` HTTPRoute directs inference traffic to two FastAPI cache replicas. The cache service uses a dedicated ephemeral Redis instance (`redis-cache`) with an LRU eviction policy; the original Redis deployment remains separate for rate-limit counters. The `real` route continues to call Qwen directly for baseline measurements.

## Setup

After deploying the existing real model and Envoy Gateway, and creating the `redis-system` namespace:

```sh
kubectl apply -f deploy/redis/redis-cache.yaml
kubectl rollout status deployment/redis-cache -n redis-system
docker build -t inference-cache:v1 services/inference-cache
kind load docker-image inference-cache:v1 --name inference-fleet
kubectl apply -f services/inference-cache/deployment.yaml \
  -f services/inference-cache/service.yaml
kubectl rollout status deployment/inference-cache
kubectl apply -f deploy/gateway/cached-inference-route.yaml
kubectl describe httproute cached-inference
```

## Exact-match caching

The service computes a SHA-256 hash of canonical JSON containing the entire eligible request, the demo client ID, and the model revision. A model upgrade should update the configured revision to invalidate prior responses. Entries expire after 300 seconds. Explicit non-streaming requests with temperature 0, a supported model and parameter set, and a valid demo client ID may be cached. Other eligible-to-forward requests bypass caching. A hit has a fresh response ID and creation time and excludes historical inference timings. Returned usage describes logical response tokens rather than compute performed on the hit.

This is an opt-in, local demonstration, not a transparent cache for every AI request. Client-supplied identities are not authenticated; do not send sensitive data. Production use requires authenticated tenant scoping, access control, and appropriate data-retention rules. Redis outages fall back to inference (tested in unit tests). Simultaneous misses can still trigger multiple model executions; request coalescing is not implemented. Streaming is not supported by this route.

## End-to-end cache test

With the Envoy port-forward running on 8080, use a fresh demo client ID to ensure a cold key. Then send identical requests:

```sh
CLIENT_ID="cache-demo-$(date +%s)"
for attempt in 1 2; do
  curl -i http://localhost:8080/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -H 'X-Inference-Backend: real-cached' \
    -H "X-Client-ID: ${CLIENT_ID}" \
    -d '{"model":"qwen-0.5b","messages":[{"role":"user","content":"What is Redis?"}],"temperature":0,"max_tokens":100}' \
    -w '\nTotal time: %{time_total}s\n'
done
```

Expected: HTTP 200 with `X-Inference-Cache: MISS`, then HTTP 200 with `X-Inference-Cache: HIT`. Inspect `X-Cache-Replica` to identify the serving cache pod.

## Initial measured results

| Metric | MISS | HIT |
| --- | ---: | ---: |
| HTTP status | 200 | 200 |
| curl total time | 4.308183 s | 0.020110 s |
| Model timing field | Present | Removed |
| Response choices | Identical | Identical |

[Recorded evidence](evidence/cache-manual-miss-hit.json) is manually transcribed from the operator's two curl outputs. The observed latency ratio was 214.23×. Both responses came from the same cache replica. The separate experiment below verifies cross-replica reuse.


## Shared cache across replicas

To intentionally target different cache service replicas, port-forward two ready cache pods directly (replace the demo pod names with the current names from `kubectl get pods -l app=inference-cache`).

```sh
kubectl port-forward pod/inference-cache-6bdc55b898-mzsdt 8092:8000
```

```sh
kubectl port-forward pod/inference-cache-6bdc55b898-xdxzw 8093:8000
```

In a third terminal:

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/test-response-cache.py --output "docs/evidence/shared-cache-${RUN_ID}.json"
```

The test uses fresh demo client IDs, verifies that the first request misses and the identical request hits a different replica, confirms a separate client and changed generation parameters miss, and checks that the original response is still cached. It compares response content via a digest instead of logging generated text. This test targets the cache pods directly; the earlier MISS/HIT test used the Envoy route end to end.

| Case | HTTP | Cache result | Latency |
| --- | --- | --- | ---: |
| Cold request on A | 200 | MISS | 4,809.012 ms |
| Identical request on B | 200 | HIT | 32.925 ms |
| Different client on B | 200 | MISS | 1,640.994 ms |
| Changed max_tokens on A | 200 | MISS | 876.385 ms |
| Original request on A | 200 | HIT | 5.939 ms |

[Recorded JSON evidence](evidence/shared-cache.json) verifies all five cases and identifies both serving replicas.

### Live TTL inspection

The script prints the exact Redis key for the original test request. Query that key (without dumping cache values):

```sh
KEY=$(python3 -c 'import json; print(json.load(open("docs/evidence/shared-cache.json"))["redis_key_for_ttl_check"])')
kubectl exec -n redis-system deployment/redis-cache -- redis-cli TTL "$KEY"
```

The [recorded TTL check](evidence/cache-ttl-check.json) returned 238 seconds remaining from the declared five-minute lifetime. A later TTL of `-2` indicates the key no longer exists. The TTL observation alone does not demonstrate refill; the next experiment does.


### Natural expiry and refill

Once the previous test key naturally expires, use the original evidence file to replay exactly the same client ID and payload. No Redis keys are deleted for this test.

```sh
python3 scripts/test-response-cache.py \
  --after-expiry docs/evidence/shared-cache.json \
  --output docs/evidence/cache-expiry-retest.json
```

The script reads the original test key's TTL via `kubectl exec` before sending requests; it refuses to proceed until the TTL is −2. It then sends the expired request to cache pod A, repeats it on B, and rechecks the TTL.

| Observation | Recorded result |
| --- | --- |
| TTL before requests | −2 (key absent) |
| Pod A | HTTP 200, MISS, 2,193.45 ms |
| Pod B | HTTP 200, HIT, 12.922 ms |
| TTL after refill | 300 seconds |

[Raw expiry evidence](evidence/cache-expiry.json) verifies a successful full cache lifecycle, including regeneration and cross-replica reuse after natural expiration. Cache fallback on Redis failure is covered by unit tests; a live Redis failure injection has not been performed.
