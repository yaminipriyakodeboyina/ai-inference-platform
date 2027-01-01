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

[Raw experiment evidence](evidence/mock-rate-limit-100-c10.json). The burst test used one Envoy proxy. The subsequent controlled experiment below verifies quota sharing across two proxies.

## Shared quota across two proxies

The saved EnvoyProxy configuration specifies two replicas; apply it and verify both proxy pods are ready. This also restores the 90/10 canary weights, which do not change the route's shared rate-limit policy.

```sh
kubectl apply -f deploy/gateway/gateway.yaml
kubectl get pods -n envoy-gateway-system \
  -l gateway.envoyproxy.io/owning-gateway-name=inference-gateway
```

Use two separate terminals to forward directly to each proxy pod (substitute the actual ready pod names). This avoids a Service port-forward selecting a single pod.

```sh
kubectl port-forward -n envoy-gateway-system pod/<proxy-a-pod> 8082:10080
```

```sh
kubectl port-forward -n envoy-gateway-system pod/<proxy-b-pod> 8083:10080
```

In a third terminal, run the controlled experiment while no unrelated mock load is active:

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/test-shared-quota.py --output "docs/evidence/shared-quota-${RUN_ID}.json"
```

The script sends separate eight-request control waves to proxy A and proxy B, then eight requests to A followed by eight to B in a third window. It records raw request results, timestamps, URLs, quota, and a strict verification verdict. It rejects ambiguous results that cross a client-clock second or include unexpected HTTP responses. The client and cluster clocks should be aligned.

| Window | Proxy A: HTTP 200 / 429 | Proxy B: HTTP 200 / 429 |
| --- | ---: | ---: |
| A-only control | 8 / 0 | — |
| B-only control | — | 8 / 0 |
| A then B, shared window | 8 / 0 | 2 / 6 |

The [recorded evidence](evidence/shared-quota.json) shows the shared window ran from 08:39:14.153530 to 08:39:14.239799 UTC on 2027-01-01. Each proxy individually admitted eight requests, but the combined wave admitted only ten. The independent controls and direct pod connections demonstrate the common Redis-backed quota. This is a local experiment with one Redis and one rate-limit service replica, not proof of production high availability.

## Per-client quota isolation

Apply the alternative policy manifest to the same `mock-rate-limit` resource. This replaces the original 10 requests/second aggregate-only rule.

```sh
kubectl apply -f deploy/gateway/mock-per-client-rate-limit.yaml
kubectl describe backendtrafficpolicy mock-rate-limit
```

The policy defines a 50 requests/second aggregate guardrail plus five requests/second per distinct `x-client-id` header value. Both applicable quotas must allow a request; the per-client maximum is not reserved capacity. A client-controlled header is suitable only for this local test; production identity should be derived from authenticated credentials.

With both direct pod port-forwards running, use:

```sh
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/test-shared-quota.py --mode per-client \
  --output "docs/evidence/per-client-quota-${RUN_ID}.json"
```

The script sends three sequential waves in one measured client-clock second.

| Request wave | HTTP 200 | HTTP 429 |
| --- | ---: | ---: |
| Customer A via proxy A (8 requests) | 5 | 3 |
| Customer A via proxy B (2 requests) | 0 | 2 |
| Customer B via proxy B (8 requests) | 5 | 3 |
| Total | 10 | 8 |

[Successful retry evidence](evidence/per-client-quota-retry.json): the combined window ran from 08:57:37.150380 to 08:57:37.264138 UTC on 2027-01-01. Switching proxies did not let Customer A bypass its limit, and Customer B retained an independent quota below the aggregate guardrail.

### Troubleshooting the initial failed run

The [initial failed run](evidence/per-client-quota.json) admitted too many requests for Customer A. [Recorded diagnostics](evidence/per-client-initial-diagnostics.md) identified Redis context cancellation and cumulative proxy counters showing fail-open admissions.

The Helm values now explicitly set a 250 ms rate-limit-service timeout and fail-closed enforcement. This prioritizes quota enforcement over availability: it returns HTTP 500 if the rate-limit decision cannot be obtained instead of silently allowing unmetered traffic. The earlier burst and shared-quota experiments were recorded before this configuration change. The successful retry confirms quota enforcement in the tested healthy-service window; it does not establish behavior during a deliberately induced service outage.

Reapply `deploy/gateway/mock-rate-limit.yaml` to restore the aggregate-only 10 requests/second experiment.

## Cleanup

Remove only the mock rate-limit policy to run unrestricted mock benchmarks again:

```sh
kubectl delete -f deploy/gateway/mock-rate-limit.yaml
```

Keep the Redis and Helm configuration available for later tests. Reapply the policy to enable enforcement again. To restore 90/10 weighted routing after rollback, reapply the saved Gateway manifest.

See the [Envoy Gateway v1.10 global rate limiting documentation](https://gateway.envoyproxy.io/v1.10/tasks/traffic/global-rate-limit/).
