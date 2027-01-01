#!/usr/bin/env python3
"""Run a bounded, concurrent HTTP inference experiment and emit raw evidence."""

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


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def nonnegative_int(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be nonnegative")
    return number


def percentile(values, fraction):
    """Nearest-rank percentile; values must be sorted."""
    return round(values[math.ceil(len(values) * fraction) - 1], 3) if values else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://localhost:8080/v1/chat/completions")
    parser.add_argument("--backend", choices=("mock", "real"), default="mock")
    parser.add_argument("--requests", type=positive_int, default=100)
    parser.add_argument("--concurrency", type=positive_int, default=10)
    parser.add_argument("--warmup", type=nonnegative_int, default=2)
    parser.add_argument("--max-tokens", type=positive_int, default=64)
    parser.add_argument("--timeout", type=positive_int, default=30)
    parser.add_argument("--output", type=Path, help="New JSON file (will not overwrite)")
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error(f"output already exists: {args.output}; choose a new filename")

    model = "mock-model" if args.backend == "mock" else "qwen-0.5b"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "What is Kubernetes?"}],
        "max_tokens": args.max_tokens,
    }).encode()
    headers = {"Content-Type": "application/json", "Connection": "close"}
    if args.backend == "real":
        headers["X-Inference-Backend"] = "real"

    def send(index):
        started = time.perf_counter()
        status, backend, tokens, error = None, None, None, None
        try:
            request = Request(args.url, data=body, headers=headers)
            with urlopen(request, timeout=args.timeout) as response:
                status = response.status
                backend = response.headers.get("X-Mock-Backend")
                result = json.load(response)
                if result.get("model") != model or not result.get("choices"):
                    error = "unexpected_response"
                elif args.backend == "mock" and not backend:
                    error = "missing_backend_header"
                else:
                    tokens = (result.get("usage") or {}).get("completion_tokens")
        except HTTPError as exc:
            status = exc.code
            error = "HTTPError"
            exc.close()
        except Exception as exc:
            error = type(exc).__name__
        return {
            "request": index,
            "status": status,
            "success": status == 200 and error is None,
            "latency_ms": round((time.perf_counter() - started) * 1000, 3),
            "mock_backend": backend,
            "completion_tokens": tokens,
            "error": error,
        }

    for index in range(args.warmup):
        result = send(-index - 1)
        if not result["success"]:
            print(json.dumps({"warmup_failed": result}, indent=2))
            return 1

    started_at = datetime.now(timezone.utc).isoformat()
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(send, range(1, args.requests + 1)))
    duration = time.perf_counter() - started

    successes = [result for result in results if result["success"]]
    latencies = sorted(result["latency_ms"] for result in successes)
    completion_tokens = sum(result["completion_tokens"] or 0 for result in successes)
    summary = {
        "started_at_utc": started_at,
        "url": args.url,
        "backend": args.backend,
        "model": model,
        "requests": args.requests,
        "concurrency": args.concurrency,
        "warmup_requests": args.warmup,
        "max_tokens": args.max_tokens,
        "timeout_seconds": args.timeout,
        "successes": len(successes),
        "failures": len(results) - len(successes),
        "http_status_counts": dict(Counter(str(r["status"]) if r["status"] else "no_response" for r in results)),
        "error_counts": dict(Counter(r["error"] for r in results if r["error"])),
        "duration_seconds": round(duration, 3),
        "successful_requests_per_second": round(len(successes) / duration, 3),
        "successful_request_latency_ms": {
            "p50": percentile(latencies, 0.50),
            "p95": percentile(latencies, 0.95),
            "p99": percentile(latencies, 0.99),
        },
        "mock_backend_counts": dict(Counter(r["mock_backend"] for r in successes if r["mock_backend"])),
        "completion_tokens": completion_tokens if args.backend == "real" else None,
        "completion_tokens_per_wall_second": round(completion_tokens / duration, 3) if args.backend == "real" else None,
        "methodology": "Sequential warmup excluded; bounded concurrent HTTP requests with fresh connections and one fixed prompt. Latency measures request initiation through complete response decoding, excluding executor queue wait. Percentiles include successful requests only. Model-internal prompt caching may affect repeated prompts.",
    }
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as file:
            json.dump({"summary": summary, "requests": results}, file, indent=2)
            file.write("\n")
    print(json.dumps(summary, indent=2))
    return 0 if len(successes) == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
