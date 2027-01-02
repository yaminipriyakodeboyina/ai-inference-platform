#!/usr/bin/env python3
"""Compare a paced managed-demo run to raw Envoy counters scraped by Prometheus."""

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen


SCOPE = 'job="monitoring/inference-envoy-proxies",namespace="envoy-gateway-system"'
LISTENER = SCOPE + ',envoy_http_conn_manager_prefix="http-10080"'
COUNTERS = {
    "listener": 'envoy_http_downstream_rq_total{' + LISTENER + '}',
    "managed_route": 'envoy_cluster_upstream_rq_total{' + SCOPE
                     + ',envoy_cluster_name="httproute/default/model-managed-demo/rule/0"}',
}
SCRAPE_SECONDS = 15


def fetch(prometheus, selector, start, end):
    # Include two scrapes on each side of the load window.
    margin = 2 * SCRAPE_SECONDS
    window = math.ceil(end - start + 2 * margin)
    params = urlencode({"query": f"{selector}[{window}s]", "time": end + margin})
    with urlopen(f"{prometheus.rstrip('/')}/api/v1/query?{params}", timeout=10) as response:
        result = json.load(response)
    if result["status"] != "success" or result["data"]["resultType"] != "matrix":
        raise ValueError("Expected raw Prometheus range-vector samples")
    return result["data"]["result"]


def counter_report(series, start, end):
    """Use bracketing samples; refuse partial coverage or observable resets."""
    samples = {}
    before = after = 0
    for item in series:
        pod = item["metric"]["pod"]
        if pod in samples:
            raise ValueError(f"Ambiguous series for {pod}")
        values = [(ts, int(value)) for ts, value in item["values"]]
        if not values or values[0][0] > start or values[-1][0] < end:
            raise ValueError(f"{pod}: need samples before and after traffic; check scrape timing")
        left = max(i for i, (ts, _) in enumerate(values) if ts <= start)
        right = next(i for i, (ts, _) in enumerate(values) if ts >= end)
        points = values[left:right + 1]
        for (t0, n0), (t1, n1) in zip(points, points[1:]):
            if n1 < n0 or not 0 < t1 - t0 < SCRAPE_SECONDS * 1.5:
                raise ValueError(f"{pod}: counter reset or missing scrape")
        before += points[0][1]
        after += points[-1][1]
        samples[pod] = points
    if not samples:
        raise ValueError("No samples found for this run; check the route, scrape targets and retention")
    return {"before": before, "after": after, "delta": after - before,
            "samples_by_proxy": samples}


def verify(load, prometheus):
    summary = load["summary"]
    if not summary["url"].endswith("/v1/models/managed-demo/chat/completions") or summary["warmup_requests"]:
        raise ValueError("Use the managed-demo URL and --warmup 0")
    start = datetime.fromisoformat(summary["started_at_utc"]).timestamp()
    end = start + summary["duration_seconds"]
    counts = {key: counter_report(fetch(prometheus, query, start, end), start, end)
              for key, query in COUNTERS.items()}
    requested = summary["scheduled_requests"]
    records = load["requests"]
    checks = {
        "all_slots_sent": requested > 0 and len(records) == requested and summary["missed_slots"] == 0,
        "all_sent_succeeded": (
            0 < len(records) == summary["requests"] == summary["successes"] and summary["failures"] == 0
            and all(r["success"] and r["status"] == 200
                    and (r["mock_backend"] or "").startswith("model-managed-demo-") for r in records)
        ),
        "counters_match_sent": len(records) > 0 and all(
            c["delta"] == len(records) for c in counts.values()
        ),
    }
    return {
        "verified": all(checks.values()),
        "checks": checks,
        "client": summary,
        "queries": COUNTERS,
        "counters": counts,
        "methodology": "Each pair is [Unix seconds, raw counter]. Compare per-proxy samples "
                       "bracketing the client run. Concurrent traffic, retries or restarts can "
                       "invalidate the comparison. Envoy may omit unused upstream series.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--load", type=Path, required=True)
    parser.add_argument("--prometheus", default="http://localhost:9090")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output already exists; choose a new filename")
    try:
        report = verify(json.loads(args.load.read_text()), args.prometheus)
    except (ValueError, KeyError, OSError) as error:
        parser.error(str(error))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    for name, counter in report["counters"].items():
        print(f"{name}: {counter['before']} -> {counter['after']} (delta {counter['delta']})")
    print("Checks:", report["checks"])
    print("Managed load verified:", report["verified"])
    print("Evidence:", args.output)
    return 0 if report["verified"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
