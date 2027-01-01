# Redis-backed global rate limiting

Envoy Proxy asks the Envoy-managed Rate Limit Service for a quota decision. The rate-limit service uses Redis for shared counters. A BackendTrafficPolicy targets the default mock HTTPRoute, leaving the header-selected real-model HTTPRoute unchanged. This demonstrates request-count limits, not token-based LLM quotas or user authentication.

The Redis instance is a single, internal, ephemeral demo Deployment. Production setups should address authentication, network isolation, availability, and memory management.

## Setup

From the repository root with the existing local kind cluster, Envoy Gateway v1.10.1, and mock backends running:

```sh
kubectl apply -f deploy/redis/redis.yaml
kubectl rollout status deployment/redis -n redis-system
kubectl exec -n redis-system deployment/redis -- redis-cli ping

helm upgrade eg oci://docker.io/envoyproxy/gateway-helm \
  --version v1.10.1 -n envoy-gateway-system --reuse-values \
  -f deploy/gateway/rate-limit-values.yaml --wait
kubectl rollout restart deployment/envoy-gateway -n envoy-gateway-system
kubectl rollout status deployment/envoy-gateway -n envoy-gateway-system

kubectl apply -f deploy/gateway/mock-rate-limit.yaml
kubectl describe backendtrafficpolicy mock-rate-limit
kubectl rollout status deployment/envoy-ratelimit -n envoy-gateway-system
```

For the recorded test, the live mock HTTPRoute also had weights of 100 stable and 0 canary following the earlier [rollback experiment](canary-routing.md).

## Burst experiment

With the Envoy port-forward active:

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/load-test.py --backend mock --requests 100 --concurrency 10 \
  --warmup 0 --output "docs/evidence/mock-rate-limit-${RUN_ID}.json"
```

The tool categorizes non-2xx HTTP responses as failures; 429 responses are the intended result here, not backend errors. Warmup is disabled so it does not consume quota. The recorded sample returned:

| Metric | Result |
| --- | ---: |
| Configured quota | 10 requests/second |
| Requests | 100 |
| HTTP 200 | 20 |
| HTTP 429 | 80 |
| Duration | 165 ms |
| Allowed requests across stable pods | 8, 7, 5 |

The sample began at 08:26:27.922903 UTC on 2027-01-01; based on the measured duration, it crossed into 08:26:28 UTC. This is consistent with two fixed-window quotas being available. The short-window computed throughput is not a sustained rate-limit capacity measurement.

[Raw experiment evidence](evidence/mock-rate-limit-100-c10.json). The test used one Envoy proxy; multi-proxy quota-sharing and per-client limits remain subsequent experiments.

## Cleanup

Remove only the mock rate-limit policy to run unrestricted mock benchmarks again:

```sh
kubectl delete -f deploy/gateway/mock-rate-limit.yaml
```

Keep the Redis and Helm configuration available for later tests. Reapply the policy to enable enforcement again. To restore 90/10 weighted routing after rollback, reapply the saved Gateway manifest.

See the [Envoy Gateway v1.10 global rate limiting documentation](https://gateway.envoyproxy.io/v1.10/tasks/traffic/global-rate-limit/).
