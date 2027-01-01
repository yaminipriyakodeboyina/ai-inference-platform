# Initial per-client rate-limit troubleshooting

The [initial experiment](per-client-quota.json) failed verification on 2027-01-01. Customer A received 10 HTTP 200 responses across the two proxies despite a 5 request/second client limit; customer B received 5 HTTP 200 and 3 HTTP 429 responses. All three waves fit within one measured client-clock second.

The BackendTrafficPolicy was accepted at generation 2 and contained the intended 50 requests/second aggregate rule and the 5 requests/second distinct `x-client-id` rule.

The Rate Limit Service log contained a Redis context cancellation at the test time:

```text
time="2027-01-01T08:53:14Z" level=warning msg="rate limit call failed with a Redis error: not sending Redis command: context canceled (1 similar errors suppressed)"
```

Subsequent read-only Envoy admin statistics showed cumulative counts for the mock route (not per-experiment deltas):

| Counter | Envoy A | Envoy B |
| --- | ---: | ---: |
| ratelimit.error | 24 | 2 |
| ratelimit.failure_mode_allowed | 24 | 2 |
| ratelimit.ok | 20 | 15 |
| ratelimit.over_limit | 80 | 9 |

These signals are consistent with rate-limit service timeouts and fail-open admission. The Envoy Gateway v1.10 [RateLimit settings](https://gateway.envoyproxy.io/v1.10/api/extension_types/#ratelimit) document a default timeout of 20 ms and fail-open behavior. Proposed local-demo mitigation: a 250 ms timeout plus fail-closed enforcement, which returns HTTP 500 when a decision cannot be obtained rather than silently admitting unmetered requests. Retry with a new evidence file; do not overwrite this initial failed run.
