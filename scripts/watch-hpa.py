#!/usr/bin/env python3
"""Record HPA CPU and replica observations during a bounded local experiment."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time


def get_json(context, name, kind):
    return json.loads(subprocess.check_output(
        ["kubectl", "--context", context, "-n", "default", "get", kind, name, "-o", "json"],
        text=True, timeout=10,
    ))


def measure(context, name):
    hpa = get_json(context, name, "hpa")
    deployment = get_json(context, name, "deployment")
    status = hpa.get("status", {})
    cpu = next((m["resource"]["current"].get("averageUtilization")
                for m in status.get("currentMetrics", [])
                if m.get("type") == "Resource" and m.get("resource", {}).get("name") == "cpu"), None)
    return {
        "observed_at_utc": datetime.now(timezone.utc).isoformat(),
        "cpu_utilization_percent": cpu,
        "hpa_current_replicas": status.get("currentReplicas"),
        "hpa_desired_replicas": status.get("desiredReplicas"),
        "deployment_ready_replicas": deployment.get("status", {}).get("readyReplicas", 0),
        "deployment_spec_replicas": deployment.get("spec", {}).get("replicas"),
        "min_replicas": hpa["spec"]["minReplicas"],
        "max_replicas": hpa["spec"]["maxReplicas"],
        "conditions": status.get("conditions", []),
    }


def verified(samples):
    scaled = False
    for sample in samples:
        if "error" in sample:
            continue
        minimum = sample["min_replicas"]
        if (sample["deployment_ready_replicas"] > minimum
                and sample["hpa_desired_replicas"] > minimum
                and sample["deployment_ready_replicas"] <= sample["max_replicas"]):
            scaled = True
        if (scaled and sample["hpa_current_replicas"] == minimum
                and sample["hpa_desired_replicas"] == minimum
                and sample["deployment_ready_replicas"] == minimum):
            return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", default="kind-inference-fleet")
    parser.add_argument("--name", default="mock-inference")
    parser.add_argument("--duration", type=float, default=480)
    parser.add_argument("--interval", type=float, default=5)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.duration <= 0 or args.interval <= 0:
        parser.error("duration and interval must be positive")
    if args.output.exists():
        parser.error("output already exists; choose a new filename")
    deadline = time.monotonic() + args.duration
    samples = []
    try:
        while time.monotonic() < deadline:
            try:
                sample = measure(args.context, args.name)
                samples.append(sample)
                print(f'{sample["observed_at_utc"]} CPU={sample["cpu_utilization_percent"]}% '
                      f'current={sample["hpa_current_replicas"]} '
                      f'desired={sample["hpa_desired_replicas"]} '
                      f'ready={sample["deployment_ready_replicas"]}', flush=True)
                if verified(samples):
                    break
            except (subprocess.SubprocessError, ValueError, KeyError) as exc:
                samples.append({"observed_at_utc": datetime.now(timezone.utc).isoformat(),
                                "error": type(exc).__name__})
                print(f"Sample failed: {type(exc).__name__}", flush=True)
            time.sleep(max(0, min(args.interval, deadline - time.monotonic())))
    except KeyboardInterrupt:
        print("Monitoring stopped; saving observations.")
    report = {
        "verified_scale_up_and_recovery": verified(samples),
        "samples": samples,
        "methodology": "Poll the HPA and deployment; verify a ready count above the minimum followed by recovery to the minimum. CPU is percentage of requested CPU, not node utilization.",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print("Scale-up and recovery verified:", report["verified_scale_up_and_recovery"])
    print("Evidence:", args.output)
    return 0 if report["verified_scale_up_and_recovery"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
