# Live observability with Prometheus and Grafana

Prometheus and Grafana run in the `monitoring` namespace of the existing `inference-fleet` cluster. Monitoring operates independently of request serving. See the [200-request burst](#recorded-evidence), [two paced runs](#findings-from-the-two-runs), and [HTTP 503 investigation](managed-demo-503.md).

## Architecture

```mermaid
flowchart LR
    Client[Client / load-test.py] -->|HTTP :8080 port-forward| Envoy[Envoy proxy pool]
    Envoy -->|HTTP| Pods[Inference backend pods]
    PM["PodMonitor: inference-envoy-proxies"] -. watched by .-> Operator["Prometheus Operator"]
    Operator -. scrape configuration .-> Prom[Prometheus]
    Prom -. GET /stats/prometheus :19001 .-> Envoy
    Prom -. scrape .-> KSM[kube-state-metrics]
    Prom -. scrape .-> Kubelet[kubelet / cAdvisor]
    Grafana[Grafana dashboard] -. PromQL .-> Prom
```

- **Envoy** emits HTTP counters, response-code counters, duration histograms, and upstream metrics on its existing named `metrics` port (19001).
- The [PodMonitor](../deploy/observability/envoy-podmonitor.yaml) declares which Envoy pods to scrape by namespace and labels. The Prometheus Operator reads the resource and generates scrape configuration. The PodMonitor does not push metric values.
- **Prometheus** polls each selected target every 15 seconds and stores time series. It also collects kube-state-metrics (object and replica state) and kubelet/cAdvisor metrics (container CPU and memory).
- **Grafana** reads those time series using PromQL via its provisioned Prometheus datasource. The [dashboard ConfigMap](../deploy/observability/inference-dashboard.yaml), labeled `grafana_dashboard: '1'`, is loaded by the Grafana sidecar.
- **Metrics Server** remains separate; Kubernetes HPA uses Metrics Server, not this Prometheus deployment.

## Install and reproduce

Prerequisites: the local cluster and Envoy Gateway from the README, plus the [managed demo controller](modeldeployment-controller.md#controller-architecture) and its example `ModelDeployment` for the managed-route experiment.

```bash
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
helm upgrade --install monitoring prometheus-community/kube-prometheus-stack \
  --version 97.3.1 --kube-context kind-inference-fleet \
  -n monitoring --create-namespace \
  -f deploy/observability/monitoring-values.yaml --wait
kubectl --context kind-inference-fleet apply \
  -f deploy/observability/envoy-podmonitor.yaml \
  -f deploy/observability/inference-dashboard.yaml
kubectl --context kind-inference-fleet get pods -n monitoring
kubectl --context kind-inference-fleet get podmonitor -n monitoring
```

Run these port-forwards in separate terminal windows:

```bash
kubectl --context kind-inference-fleet -n monitoring \
  port-forward svc/monitoring-kube-prometheus-prometheus 9090:9090
```

```bash
kubectl --context kind-inference-fleet -n monitoring \
  port-forward svc/monitoring-grafana 3000:80
```

Open [Prometheus](http://localhost:9090/query). For [Grafana](http://localhost:3000), the username is `admin`; retrieve the generated password locally (do not commit or share it):

```bash
kubectl --context kind-inference-fleet -n monitoring get secret monitoring-grafana \
  -o jsonpath='{.data.admin-password}' | base64 --decode; echo
```

Open Dashboards → **Inference Fleet — Gateway & Kubernetes**, or [open the provisioned dashboard](http://localhost:3000/d/inference-platform-overview/). The dashboard includes 12 panels and is provisioned with its datasource UID `prometheus`. If a new dashboard has no historical data, wait for the next scrapes and generate traffic.

## How Grafana discovers the dashboard

Helm installs the Grafana application and two helper containers in a single pod. When Kubernetes reports `3/3`, all three containers are ready.

| Container | What it reads | What it does |
| --- | --- | --- |
| `grafana-sc-datasources` | Helm's `monitoring-kube-prometheus-grafana-datasource` ConfigMap with `grafana_datasource=1` | Writes connection settings under `/etc/grafana/provisioning/datasources` |
| `grafana-sc-dashboard` | The project's [ConfigMap](../deploy/observability/inference-dashboard.yaml) with `grafana_dashboard=1` | Writes `inference-platform-overview.json` under `/tmp/dashboards` |
| `grafana` | The two shared directories | Loads the dashboard and runs each panel's query against its data source |

The Helm chart supplies the data source label and URL. The [project values](../deploy/observability/monitoring-values.yaml) only override selected chart defaults. The panels refer to the data source by UID `prometheus`, which resolves to `http://monitoring-kube-prometheus-prometheus.monitoring:9090/` inside this cluster. Only browser access requires the local Grafana port-forward. Prometheus continues scraping when the browser is closed.

Helm also creates the `monitoring-grafana` Secret. Kubernetes injects its `admin-user` and `admin-password` keys into the Grafana container through `GF_SECURITY_ADMIN_USER` and `GF_SECURITY_ADMIN_PASSWORD`. Grafana uses those values to initialize its administrator on first startup. Changing the Secret alone does not reset an existing account's password.

To inspect provisioning without displaying credentials, run these commands from the repository root.

```bash
kubectl --context kind-inference-fleet -n monitoring get pods -l app.kubernetes.io/name=grafana
kubectl --context kind-inference-fleet -n monitoring get configmap -l grafana_datasource=1
kubectl --context kind-inference-fleet -n monitoring get configmap -l grafana_dashboard=1 -o name | grep inference-platform
kubectl --context kind-inference-fleet -n monitoring exec deployment/monitoring-grafana \
  -c grafana -- ls /tmp/dashboards/inference-platform-overview.json
```

For a panel change, edit the dashboard JSON in the repository and reapply the ConfigMap. The dashboard sidecar watches the Kubernetes object and updates the shared file. Provisioning makes the same panel definitions available on a fresh cluster.

## Prometheus queries

Run these expressions in the Prometheus query UI. Switch from Table to Graph to see time series.

**Scrape health** (one value per proxy, expected 1 on both):

```promql
up{namespace="envoy-gateway-system",job="monitoring/inference-envoy-proxies"}
```

**Customer-facing cumulative request count:**

```promql
sum(envoy_http_downstream_rq_total{
  namespace="envoy-gateway-system",
  envoy_http_conn_manager_prefix="http-10080"
})
```

**Customer-facing requests per second, averaged over a minute:**

```promql
sum(rate(envoy_http_downstream_rq_total{
  namespace="envoy-gateway-system",
  envoy_http_conn_manager_prefix="http-10080"
}[1m]))
```

The filter limits this view to Envoy's HTTP listener serving inference, not metrics/readiness/admin traffic. Counter values reset when proxy processes restart; only compare before/after values within an uninterrupted run. One-minute rates are estimated from sampled counters, not instantaneous peak throughput.

**Gateway p95 request duration (milliseconds):**

```promql
histogram_quantile(0.95, sum by (le) (rate(
  envoy_http_downstream_rq_time_bucket{
    namespace="envoy-gateway-system",
    envoy_http_conn_manager_prefix="http-10080"
  }[1m]
)))
```

The histogram estimates percentiles from bucket counts; the load generator measures client-observed latency separately.

## Controlled request verification

1. Start the Envoy service port-forward to 8080 as shown in the README and verify the managed model route returns HTTP 200 before taking the baseline.
2. Capture the cumulative counter in Prometheus after the next scrape. Avoid unrelated inference traffic during the experiment.
3. Generate 200 requests using a unique output name (`--warmup 0` prevents warmup traffic from affecting the counter):

```bash
RUN_ID=$(date +%Y%m%d-%H%M%S)
python3 scripts/load-test.py \
  --url http://localhost:8080/v1/models/managed-demo/chat/completions \
  --backend mock --requests 200 --concurrency 10 --warmup 0 \
  --output "docs/evidence/prometheus-managed-load-200-${RUN_ID}.json"
```

4. After the next scrape, compare the new counter with the baseline and the script's request count. The controlled run observed 3 → 203, confirming exactly 200 additional requests, with all 200 HTTP 200. Both Envoy targets were UP. Port-forwarding a Service selects one backing pod for the tunnel, so this is not a two-proxy load-distribution test.

## Recorded evidence

| Artifact | Observation |
| --- | --- |
| [Baseline](evidence/prometheus-envoy-baseline.json) | Two Envoy scrape targets UP; total 3 |
| [Initial attempt](evidence/prometheus-managed-load-200.json) | Local port-forward unavailable; all 200 requests failed with URLError; preserved as troubleshooting evidence, excluded from success metrics |
| [Successful retry](evidence/prometheus-managed-load-200-retry.json) | 200/200 HTTP 200, 94/106 backend distribution, 0.347 seconds |
| [Counter verification](evidence/prometheus-envoy-load-verification.json) | 203 total; delta of 200 matches the load test |
| [Prometheus count](images/prometheus-request-count.jpg) / [rate](images/prometheus-request-rate.jpg) | Actual browser screenshots from the controlled experiment |
| [Grafana gateway](images/grafana-gateway-overview.jpg) / [Kubernetes](images/grafana-kubernetes-overview.jpg) | Actual live dashboard screenshots after the burst |

Prometheus graph timestamps are UTC in these screenshots (January 2); Grafana uses browser-local Pacific time (January 1). Both show the same run at approximately 07:31 UTC / 11:31 PM Pacific. The dashboard was captured after the load ended, so current request rate is zero while historical graphs show the burst. The 15-second sampling interval and one-minute rate smooth the sub-second burst; the rate graph is not comparable to the load generator's short-run request throughput. The HPA panel shows the current three-replica baseline, not the prior autoscaling experiment.

## Scope and limitations

This uses a lightweight local Helm configuration with six-hour retention, no Alertmanager, and no dedicated storage configuration. The dashboard observes Envoy and Kubernetes workload metrics. Custom application-level cache HIT/MISS metrics, model token throughput, controller reconciliation counters, alerting, and production-scale monitoring are outside this milestone. The dashboard and screenshots are reproducible local evidence, not a production SLA or capacity claim.

## Sustained traffic on the managed route

The earlier 200-request burst finished in less than one scrape interval. To see a steady rate in Grafana, the paced experiment schedules 1,200 requests over two minutes. The test exercises Envoy and the two Go-managed mock pods. It leaves the stable backend's HPA and quota configuration unchanged.

For the test and verification, keep the [Envoy port-forward](../README.md#4-send-requests-through-envoy) on 8080 and Prometheus on 9090. Use port 3000 to view Grafana. Send one successful managed-demo request first and allow 30 seconds for Prometheus to observe a baseline. This matters because Envoy can create the upstream counter on first use. Keep other requests off this gateway during the comparison.

```bash
URL=http://localhost:8080/v1/models/managed-demo/chat/completions
curl -fsS "$URL" -H 'Content-Type: application/json' \
  -d '{"model":"mock-model","messages":[{"role":"user","content":"Hello"}]}'
sleep 30

RUN_ID=$(date +%Y%m%d-%H%M%S)
REPORT="docs/evidence/managed-sustained-${RUN_ID}"
python3 scripts/load-test.py --url "$URL" --backend mock \
  --requests 1200 --rps 10 --concurrency 8 --warmup 0 --timeout 5 \
  --output "${REPORT}.json"
```

- `--rps 10` schedules one start every 100 ms. Omitting the flag retains the original burst behavior.
- `--concurrency 8` allows up to eight requests in flight. The rate is shared across the workers.
- `--warmup 0` keeps unmeasured requests out of the counter comparison.
- `--timeout 5` sets the HTTP socket timeout in seconds.

When all workers are busy or the scheduler has missed a whole slot, the generator skips it. The report distinguishes these missed slots from requests that reached the network and failed. The generator exits with status 1 for either condition and saves the report for diagnosis. Each measured request has a slot number and an actual start offset in milliseconds.

### Verify against Prometheus

After the run, wait for fresh scrapes and execute the verifier in the same terminal. Run this step even if the generator reported missed slots.

```bash
sleep 30
python3 scripts/verify-managed-load.py \
  --load "${REPORT}.json" --output "${REPORT}-prometheus.json"
```

The [verifier](../scripts/verify-managed-load.py) reads raw samples bracketing the client timestamps on each Envoy proxy. It sums each proxy's change in the HTTP listener counter and separately checks the upstream counter for `httproute/default/model-managed-demo/rule/0`. A proxy that has never used this upstream may have no route series. Each available series needs before-and-after samples at the configured 15-second cadence. Missing coverage, gaps or visible counter resets invalidate the measurement. The original run must still be within the six-hour retention period.

The report checks whether all scheduled requests were sent, all sent requests returned HTTP 200 from the expected backend, and both counter increases match the number sent. The counters cover entire scrape intervals. Concurrent traffic on the listener or an upstream retry can cause a mismatch, so use a quiet local gateway. The load test measures latency from client dispatch through response decoding, including local port-forward overhead.

For a time series of requests per second specific to this route, paste this into Prometheus and select Graph:

```promql
sum(rate(envoy_cluster_upstream_rq_total{
  job="monitoring/inference-envoy-proxies",
  envoy_cluster_name="httproute/default/model-managed-demo/rule/0"
}[1m]))
```

### Findings from the two runs

Both tests targeted 10 requests/s over 120 seconds through the same port-forward, with no warmup. The worker limit is the number of Python threads in the client pool. It controls how many requests can overlap without changing the number of Kubernetes pods. A slow request can still be in progress when the next request is due.

| Run | HTTP listener | Managed upstream | Requests sent | Successful | Missed slots |
| --- | --- | --- | ---: | ---: | ---: |
| [4 workers](evidence/managed-sustained-10rps-120s-prometheus.json) | 204 → 1,401 | 201 → 1,398 | 1,197 | 1,197 | 3 |
| [8 workers](evidence/managed-sustained-10rps-120s-c8-prometheus.json) | 1,401 → 2,600 | 1,398 → 2,597 | 1,199 | 1,198 | 1 |

**Missed starts.** In the [four-worker trace](evidence/managed-sustained-10rps-120s.json), slots 957, 996 and 997 were absent. All four workers had requests in progress at each of those scheduled times. In the [eight-worker trace](evidence/managed-sustained-10rps-120s-c8.json), all eight workers had requests in progress at slot 929. You can reconstruct each in-flight interval from `started_offset_ms` and `latency_ms`. Slot N was due at `(N - 1) * 100` ms. These observations leave the underlying source of the latency spikes open.

**HTTP 503.** The second run's request 564 returned 503. The [Envoy log extract](evidence/managed-sustained-envoy-logs.json) records `UC` and `upstream_reset_before_response_started{connection_termination}` at 08:00:26.940 UTC on January 2, 2027. The upstream was `10.244.0.33:8000`. Both serving pods were ready with zero restarts when checked after the run. The [incident report](managed-demo-503.md) correlates the client record with the [upstream connection trace](evidence/managed-demo-503-trace.json), explains the five-second timing, and documents a proposed mitigation and rollback plan. No resilience policy was applied.

Both verification reports correctly show `verified: false`. Each has `counters_match_sent: true`, but the strict check requires every scheduled request to be sent and succeed. The second run also failed the HTTP success check. These two short laptop experiments cannot establish a capacity limit or isolate the effect of changing the worker count.

![Grafana during the second paced run](images/grafana-managed-sustained.jpg)
