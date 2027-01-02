# Investigating an HTTP 503 on the managed inference route

**Status — mitigation proposed, root cause unconfirmed.** During two local runs, Envoy recorded 2,395 successful responses and one HTTP 503. The connection to a mock backend closed before the response began. The timing suggests a race with the backend's keep-alive timeout. The proposed policy passed Kubernetes server-side dry-run validation. No timeout or retry change has been deployed or tested under live traffic.

## What failed

The [paced experiment](observability.md#sustained-traffic-on-the-managed-route) sent the same non-streaming POST to `/v1/models/managed-demo/chat/completions` at a target of 10 requests per second. The client opened a fresh connection per request. Envoy managed a separate pool of connections to two mock pods.

| Client worker limit | Scheduled | Sent | HTTP 200 | HTTP 503 | Skipped before dispatch |
| --- | ---: | ---: | ---: | ---: | ---: |
| [4](evidence/managed-sustained-10rps-120s.json) | 1,200 | 1,197 | 1,197 | 0 | 957, 996, 997 |
| [8](evidence/managed-sustained-10rps-120s-c8.json) | 1,200 | 1,199 | 1,198 | 1 | 929 |

The worker limit controls how many requests the Python client can have in flight. All workers were busy at four scheduled start times. Those slots produced no HTTP request. Prometheus confirmed all 2,396 dispatched requests at both the listener and the managed route. See the [first counter comparison](evidence/managed-sustained-10rps-120s-prometheus.json), [second counter comparison](evidence/managed-sustained-10rps-120s-c8-prometheus.json) and [Envoy log totals](evidence/managed-sustained-envoy-logs.json).

**Request 564** in the second run was sent 56.303 seconds after the run began. It returned HTTP 503 in 9.129 ms. The number 564 identifies the scheduled slot in the client report. Envoy assigned its own request ID, `990de7d9-9af0-4e48-900b-f5e6d6cc1973`. The unique error status and timestamps link the two records.

## Evidence from the connection

The [connection trace](evidence/managed-demo-503-trace.json) captures the Envoy records, matching backend access lines and Uvicorn startup settings. All three Envoy entries below used the address pair `10.244.0.13:52762` → `10.244.0.33:8000` on January 2, 2027.

| Envoy start time (UTC) | Duration | Status | Observation |
| --- | ---: | ---: | --- |
| 08:00:21.437 | 1 ms | 200 | Uvicorn logged the request |
| 08:00:21.938 | 1 ms | 200 | Uvicorn logged the request |
| 08:00:26.940 | 3 ms | 503 | Envoy reported `UC` and no matching Uvicorn access entry was found |

```mermaid
sequenceDiagram
    participant C as Python load generator
    participant E as Envoy proxy
    participant B as Managed mock pod
    E->>B: Previous POST on this connection
    B-->>E: HTTP 200
    Note over E,B: 5.002 s between Envoy request starts
    C->>E: POST at client slot 564
    Note over E,B: Upstream connection ends before response headers
    E-->>C: HTTP 503
    Note over E,B: Same pod answers another connection with HTTP 200
```

At 08:00:27.143 UTC, the same backend returned HTTP 200 on a different connection, 203 ms after the failed request started.

Envoy recorded `upstream_reset_before_response_started{connection_termination}`. Its [UC flag](https://www.envoyproxy.io/docs/envoy/latest/configuration/observability/access_log/usage) indicates an upstream connection termination. Both backend pods were ready with zero restarts when checked after the test.

**Why keep-alive is a plausible cause.** The last two Envoy request starts were 5.002 seconds apart. The previous response took about 1 ms. The running Uvicorn process used its [five-second keep-alive default](https://uvicorn.dev/settings/) with no command-line or environment override. Even at 10 requests/s, an individual connection can sit idle while others handle traffic. Envoy may have tried to reuse this connection as the backend closed it.

**What remains unknown.** The timestamps measure request starts. The exact idle interval on the wire is unknown. The logs cannot establish which side initiated the close or whether the backend started processing the POST. An absent access entry alone cannot rule out execution. No packet capture was collected.

## Proposed resolution

Test the idle timeout first. Apply a retry policy in a separate experiment so that a successful retry cannot mask a recurring connection problem.

| Setting | Proposed behavior | Scope |
| --- | --- | --- |
| Envoy upstream HTTP idle timeout | Retire an unused connection after 4 seconds, before the backend's 5-second limit | `BackendTrafficPolicy.spec.timeout.http.connectionIdleTimeout` on `model-managed-demo` |
| Uvicorn keep-alive | Keep the existing 5-second default | [Mock image startup command](../services/mock-inference/Dockerfile), flag `--timeout-keep-alive` if explicitly set later |
| Retry limit | At most one additional upstream attempt on connection failure or reset before request headers are sent | `BackendTrafficPolicy.spec.retry` on the same route |

The [idle timeout](https://gateway.envoyproxy.io/docs/api/extension_types/) applies while a connection has no active requests. A running inference can take longer than four seconds. Retiring connections earlier can increase connection setup costs.

This example targets the Go controller's generated HTTPRoute. The separate `mock-rate-limit` policy targets `mock-inference`. The example is documentation only.

```yaml
apiVersion: gateway.envoyproxy.io/v1alpha1
kind: BackendTrafficPolicy
metadata:
  name: managed-demo-resilience
  namespace: default
spec:
  targetRefs:
    - group: gateway.networking.k8s.io
      kind: HTTPRoute
      name: model-managed-demo
  timeout:
    http:
      connectionIdleTimeout: 4s
  retry:
    numRetries: 1
    retryOn:
      triggers:
        - connect-failure
        - reset-before-request
```

**Retry boundary.** A connection can close after a POST reaches the backend but before the response arrives. A blanket retry on 503 could execute or bill for inference twice. The [narrow retry triggers](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/router_filter) cover failed connection establishment and resets before Envoy sends headers. Request 564 may have fallen outside those conditions. Broader retries would require a way to deduplicate repeated work.

## How to verify the mitigation later

1. **Baseline.** Repeat the [same paced runs](observability.md#sustained-traffic-on-the-managed-route) with four and eight client workers. Keep the prompt, rate, route, pod count and duration fixed. Add a controlled test around five seconds of idle time and check upstream address pairs for actual connection reuse.
2. **Timeout only.** Test the example without the `retry` section. Check the policy's acceptance status and the effective Envoy configuration. Verify that idle connections are retired before the backend limit and that active requests can run longer than four seconds.
3. **One restricted retry.** Test the combined policy separately. Confirm a pre-send failure can recover and a failure after dispatch cannot cause duplicate execution. Record client outcomes, upstream attempts, retry counts, connection churn, UC events and p95/p99 latency.
4. **Interpretation.** The [current verifier](../scripts/verify-managed-load.py) assumes one upstream attempt per client request. With retries, reconcile downstream requests and upstream attempts separately. Keep missed client slots separate from HTTP failures. Repeat trials before attributing any improvement to the change.
5. **Rollback.** If the new policy causes regressions, remove only the proposed route-specific policy and verify the original route and metrics. Preserve the existing quota policy and controller-managed resources.

To validate the example without creating a policy, save the YAML to a temporary file and use a server dry run.

```bash
kubectl --context kind-inference-fleet apply --dry-run=server \
  -f /tmp/managed-demo-resilience.yaml
```

This checks API admission against the installed CRD. Envoy reconciliation and runtime behavior still need a live experiment.
