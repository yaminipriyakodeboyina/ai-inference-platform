# Weighted canary routing

The existing mock Service stays stable with three replicas. The canary is a separate one-replica Deployment and ClusterIP Service using the same mock image with a simulated 50 ms inference delay. This is a configuration canary, not a new model version. Separate selectors prevent canary pods from accidentally becoming endpoints of the stable Service.

If the optional [mock rate-limit policy](rate-limiting.md#cleanup) is active, remove it before collecting these unrestricted canary benchmarks.

From the repository root:

```sh
kubectl apply -f services/mock-inference/canary.yaml
kubectl rollout status deployment/mock-inference-canary
kubectl get endpointslices -l kubernetes.io/service-name=mock-inference-canary
kubectl apply -f deploy/gateway/gateway.yaml
kubectl describe httproute mock-inference
```

The default mock HTTPRoute uses relative weights 90 and 10. The real inference header route is not changed. Once Envoy has reconciled the route, leave the Envoy port-forward running and sample traffic without the real-inference header:

```sh
python3 scripts/load-test.py --backend mock --requests 500 --concurrency 10 \
  --output docs/evidence/mock-canary-90-10.json
```

Pod names beginning with `mock-inference-canary-` identify the canary. Combine the remaining mock pod counts for stable traffic. An observed split will only approximately match the configured weights.

## Rollback without redeploying

Patch the **live** HTTPRoute, keeping the desired 90/10 weights in the repository for reproducibility:

```sh
kubectl patch httproute mock-inference --type=json -p='[
  {"op":"replace","path":"/spec/rules/0/backendRefs/0/weight","value":100},
  {"op":"replace","path":"/spec/rules/0/backendRefs/1/weight","value":0}
]'
kubectl describe httproute mock-inference
kubectl get pods -l app=mock-inference-canary
```

After Envoy reconciles the route, run the same load test with a new evidence filename:

```sh
python3 scripts/load-test.py --backend mock --requests 500 --concurrency 10 \
  --output docs/evidence/mock-canary-rollback.json
```

Zero-weight routing stops new requests to the canary once the updated configuration is active; it does not cancel requests already in flight. Reapply `deploy/gateway/gateway.yaml` to restore the 90/10 experiment when desired. Use unique output filenames for subsequent runs; the committed evidence files are not overwritten.

## Observed results

| Metric | 90/10 rollout | 100/0 rollback |
| --- | ---: | ---: |
| HTTP 200 responses | 500/500 | 500/500 |
| Stable requests | 451 (90.2%) | 500 (100%) |
| Canary requests | 49 (9.8%) | 0 (0%) |
| Requests/s | 676.004 | 904.784 |
| P50 latency (ms) | 8.561 | 10.299 |
| P95 latency (ms) | 59.791 | 16.994 |
| P99 latency (ms) | 63.946 | 18.877 |

Raw evidence: [90/10 load sample](evidence/mock-canary-90-10.json) and [rollback load sample](evidence/mock-canary-rollback.json). The canary Deployment remained ready after the live patch. The P95 reduction of about 72% is consistent with removing the deliberately delayed backend from traffic. Median latency was slightly higher in the rollback sample. These are two short local samples, not a sustained performance comparison or a measurement of rollback convergence time.
