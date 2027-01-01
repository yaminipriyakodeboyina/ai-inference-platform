#!/usr/bin/env python3
"""Verify a 10-request/s quota shared by two directly forwarded Envoy pods."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BODY = json.dumps({
    "model": "mock-model",
    "messages": [{"role": "user", "content": "What is Kubernetes?"}],
    "max_tokens": 64,
}).encode()
WAVE_SIZE = 8


def send(url):
    start = time.perf_counter()
    status, backend, error = None, None, None
    try:
        req = Request(url, data=BODY, headers={
            "Content-Type": "application/json", "Connection": "close",
        })
        with urlopen(req, timeout=5) as response:
            status = response.status
            backend = response.headers.get("X-Mock-Backend")
            payload = json.load(response)
            if status == 200 and (not backend or payload.get("model") != "mock-model"
                                  or not payload.get("choices")):
                error = "unexpected_response"
    except HTTPError as exc:
        status = exc.code
        if status != 429:
            error = "HTTPError"
        exc.close()
    except Exception as exc:
        error = type(exc).__name__
    return {"status": status, "backend": backend, "error": error,
            "latency_ms": round((time.perf_counter() - start) * 1000, 3)}


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def run_window(name, waves, pool):
    # Start well inside the next local wall-clock second, with no warmup traffic.
    target = math.floor(time.time()) + 1.15
    time.sleep(max(0, target - time.time()))
    start = time.time()
    results = {}
    for proxy, url in waves:
        raw = list(pool.map(send, [url] * WAVE_SIZE))
        results[proxy] = {
            "url": url,
            "http_status_counts": dict(Counter(
                str(r["status"]) if r["status"] is not None else "no_response" for r in raw
            )),
            "errors": [r["error"] for r in raw if r["error"]],
            "requests": raw,
        }
    end = time.time()
    return {"name": name, "start_utc": utc(start), "end_utc": utc(end),
            "within_one_client_second": math.floor(start) == math.floor(end),
            "proxies": results}


def quota_verified(windows):
    expected = [
        {"A": {"200": 8}},
        {"B": {"200": 8}},
        {"A": {"200": 8}, "B": {"200": 2, "429": 6}},
    ]
    if len(windows) != len(expected):
        return False
    for window, counts in zip(windows, expected):
        if not window["within_one_client_second"] or set(window["proxies"]) != set(counts):
            return False
        for proxy, wanted in counts.items():
            observed = window["proxies"][proxy]
            if observed["errors"] or observed["http_status_counts"] != wanted:
                return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url-a", default="http://localhost:8082/v1/chat/completions")
    parser.add_argument("--url-b", default="http://localhost:8083/v1/chat/completions")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.url_a == args.url_b:
        parser.error("two distinct pod-forwarded URLs are required")
    if args.output.exists():
        parser.error("output already exists; choose a new filename")

    with ThreadPoolExecutor(max_workers=WAVE_SIZE) as pool:
        windows = [
            run_window("A only", [("A", args.url_a)], pool),
            run_window("B only", [("B", args.url_b)], pool),
            run_window("Shared quota: A then B", [("A", args.url_a), ("B", args.url_b)], pool),
        ]
    verified = quota_verified(windows)
    output = {
        "quota": {"requests": 10, "unit": "Second"},
        "requests_per_wave": WAVE_SIZE,
        "verified": verified,
        "methodology": "Two direct pod port-forwards. Each individual control uses a separate one-second window. In the combined window, eight concurrent requests go to A, then eight to B. The exact expected counts are checked only when every sample fits inside one client-clock second; the cluster and client clocks must agree and no unrelated mock traffic should run.",
        "windows": windows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as file:
        json.dump(output, file, indent=2)
        file.write("\n")
    for window in windows:
        counts = {name: proxy["http_status_counts"] for name, proxy in window["proxies"].items()}
        print(f'{window["name"]}: {counts}; single client second={window["within_one_client_second"]}')
    print("Shared quota verified:", verified)
    print(f"Evidence: {args.output}")
    return 0 if verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
