#!/usr/bin/env python3
"""Verify exact-match, cross-replica inference caching with two direct pod forwards."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import subprocess
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid


def digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def send(name, url, client_id, payload):
    start = time.perf_counter()
    result = {"case": name, "url": url, "client_id": client_id, "request": payload,
              "http_status": None, "cache_status": None, "cache_replica": None,
              "cache_write": None, "completion_id": None, "choices_sha256": None,
              "model_timings_present": None, "error": None}
    try:
        request = Request(url, data=json.dumps(payload).encode(), headers={
            "Content-Type": "application/json", "X-Client-ID": client_id,
            "X-Inference-Backend": "real-cached", "Connection": "close",
        })
        with urlopen(request, timeout=120) as response:
            result["http_status"] = response.status
            result["cache_status"] = response.headers.get("X-Inference-Cache")
            result["cache_replica"] = response.headers.get("X-Cache-Replica")
            result["cache_write"] = response.headers.get("X-Cache-Write")
            data = json.load(response)
            result["completion_id"] = data.get("id")
            result["model_timings_present"] = "timings" in data
            if data.get("model") != payload["model"] or not data.get("choices"):
                result["error"] = "unexpected_completion"
            else:
                result["choices_sha256"] = digest(data["choices"])
    except HTTPError as exc:
        result["http_status"] = exc.code
        result["error"] = "HTTPError"
        exc.close()
    except Exception as exc:
        result["error"] = type(exc).__name__
    result["latency_ms"] = round((time.perf_counter() - start) * 1000, 3)
    return result


def verified(cases):
    expected = {
        "cold_on_a": "MISS", "same_request_on_b": "HIT",
        "other_client_on_b": "MISS", "changed_max_tokens_on_a": "MISS",
        "original_on_a": "HIT",
    }
    if len(cases) != len(expected):
        return False
    by_name = {case["case"]: case for case in cases}
    if set(by_name) != set(expected):
        return False
    for name, cache_status in expected.items():
        c = by_name[name]
        if (c["http_status"] != 200 or c["error"] or c["cache_write"]
                or c["cache_status"] != cache_status or not c["cache_replica"]
                or not c["choices_sha256"] or not c["completion_id"]):
            return False
    first, second, last = (by_name[name] for name in
                           ("cold_on_a", "same_request_on_b", "original_on_a"))
    return (
        first["cache_replica"] != second["cache_replica"]
        and first["choices_sha256"] == second["choices_sha256"] == last["choices_sha256"]
        and len({first["completion_id"], second["completion_id"], last["completion_id"]}) == 3
        and second["model_timings_present"] is False and last["model_timings_present"] is False
        and by_name["other_client_on_b"]["cache_replica"] == second["cache_replica"]
        and by_name["changed_max_tokens_on_a"]["cache_replica"] == first["cache_replica"]
        and last["cache_replica"] == first["cache_replica"]
    )


def expiry_verified(cases, ttl_before, ttl_after):
    if ttl_before != -2 or not 0 < ttl_after <= 300 or len(cases) != 2:
        return False
    first, second = cases
    return (
        all(c["http_status"] == 200 and not c["error"] and not c["cache_write"]
            and c["cache_replica"] and c["completion_id"] and c["choices_sha256"]
            for c in cases)
        and first["cache_status"] == "MISS" and second["cache_status"] == "HIT"
        and first["cache_replica"] != second["cache_replica"]
        and first["choices_sha256"] == second["choices_sha256"]
        and first["completion_id"] != second["completion_id"]
        and second["model_timings_present"] is False
    )


def redis_ttl(key):
    # Read only, scoped to the exact demo key in the dedicated cache Deployment.
    return int(subprocess.check_output([
        "kubectl", "--context", "kind-inference-fleet", "exec", "-n", "redis-system",
        "deployment/redis-cache", "--", "redis-cli", "TTL", key,
    ], text=True, timeout=10).strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url-a", default="http://localhost:8092/v1/chat/completions")
    parser.add_argument("--url-b", default="http://localhost:8093/v1/chat/completions")
    parser.add_argument("--model-revision", default="qwen-0.5b-v1",
                        help="Deployed model revision, used only to calculate the Redis key for inspection")
    parser.add_argument("--after-expiry", type=Path, help="Previous verified shared-cache JSON; retry its exact key after natural expiry")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.url_a == args.url_b:
        parser.error("two distinct pod-forwarded URLs are required")
    if args.output.exists():
        parser.error("output already exists; choose a new filename")
    started = datetime.now(timezone.utc).isoformat()
    if args.after_expiry:
        previous = json.loads(args.after_expiry.read_text())
        if not previous.get("verified"):
            parser.error("previous shared-cache experiment must be verified")
        original = next(c for c in previous["cases"] if c["case"] == "cold_on_a")
        payload, client_a = original["request"], original["client_id"]
        redis_key = "inference-cache:v1:" + digest([args.model_revision, client_a, payload])
        if redis_key != previous["redis_key_for_ttl_check"]:
            parser.error("previous key does not match request, client, and model revision")
        ttl_before = redis_ttl(redis_key)
        if ttl_before != -2:
            parser.error(f"expected expired key (-2); current TTL is {ttl_before}. Wait for natural expiry.")
        cases = [
            send("expired_request_on_a", args.url_a, client_a, payload),
            send("refilled_request_on_b", args.url_b, client_a, payload),
        ]
        ttl_after = redis_ttl(redis_key)
        passed = expiry_verified(cases, ttl_before, ttl_after)
        report = {
            "started_at_utc": started, "verified": passed, "prior_evidence": str(args.after_expiry),
            "redis_key_for_ttl_check": redis_key, "ttl_before": ttl_before, "ttl_after": ttl_after,
            "methodology": "Read the exact prior test key's TTL after natural expiration (-2); resend the original payload and client to A, then to B; verify MISS, HIT, matching choices, different replicas and response IDs, and a new positive TTL. No cache entries are deleted.",
            "cases": cases,
        }
    else:
        run_id = uuid.uuid4().hex[:12]
        client_a, client_b = f"cache-test-a-{run_id}", f"cache-test-b-{run_id}"
        payload = {"model": "qwen-0.5b",
                   "messages": [{"role": "user", "content": "Explain what a Kubernetes Service does."}],
                   "temperature": 0, "max_tokens": 64}
        cases = [
            send("cold_on_a", args.url_a, client_a, payload),
            send("same_request_on_b", args.url_b, client_a, payload),
            send("other_client_on_b", args.url_b, client_b, payload),
            send("changed_max_tokens_on_a", args.url_a, client_a, {**payload, "max_tokens": 32}),
            send("original_on_a", args.url_a, client_a, payload),
        ]
        passed = verified(cases)
        redis_key = "inference-cache:v1:" + digest([args.model_revision, client_a, payload])
        report = {
            "started_at_utc": started, "verified": passed, "redis_key_for_ttl_check": redis_key,
            "methodology": "Two direct cache-pod port-forwards; fresh demo client IDs; sequential non-streaming deterministic requests. Separate client and changed-parameter cases must miss. A cross-replica hit must have the same choices digest, a fresh response ID, and no historical inference timings. This is not a sustained load test.",
            "cases": cases,
        }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    for c in cases:
        print(f'{c["case"]}: HTTP {c["http_status"]}, {c["cache_status"]}, '
              f'{c["cache_replica"]}, {c["latency_ms"]} ms')
    if args.after_expiry:
        print(f"TTL before: {ttl_before}; TTL after refill: {ttl_after}")
        print("Expiry and refill verified:", passed)
    else:
        print("Shared cache verified:", passed)
    print("Redis key for TTL check:", redis_key)
    print(f"Evidence: {args.output}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
