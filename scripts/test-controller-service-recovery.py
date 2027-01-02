#!/usr/bin/env python3
"""Delete only the owned local demo Service and verify automatic recreation."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import time

BASE = ["kubectl", "--context", "kind-inference-fleet", "-n", "default"]
MODEL = "managed-demo"
CHILD = "model-managed-demo"


def kubectl(*args):
    return subprocess.check_output(BASE + list(args), text=True, timeout=10)


def get(kind, name):
    raw = kubectl("get", kind, name, "-o", "json", "--ignore-not-found")
    return json.loads(raw) if raw.strip() else None


def owned_by(obj, model):
    return obj is not None and any(
        ref.get("controller") is True
        and ref.get("uid") == model["metadata"]["uid"]
        and ref.get("kind") == "ModelDeployment"
        and ref.get("name") == MODEL
        for ref in obj["metadata"].get("ownerReferences", [])
    )


def summary(service):
    return {
        "uid": service["metadata"]["uid"],
        "cluster_ip": service["spec"].get("clusterIP"),
        "selector": service["spec"].get("selector"),
        "ports": service["spec"].get("ports"),
        "owner_references": service["metadata"].get("ownerReferences", []),
    }


def restored(service, before, model):
    return bool(
        owned_by(service, model)
        and service["metadata"]["uid"] != before["uid"]
        and service["spec"].get("selector") == before["selector"]
        and service["spec"].get("ports") == before["ports"]
        and service["spec"].get("clusterIP")
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("output exists; use a new evidence filename")
    if not 0 < args.timeout <= 300:
        parser.error("timeout must be between 0 and 300 seconds")
    model = get("modeldeployment", MODEL)
    service = get("service", CHILD)
    if model is None or not owned_by(service, model):
        parser.error("refusing to delete: the demo Service is not owned by managed-demo")
    if not any(c.get("type") == "Ready" and c.get("status") == "True"
               and c.get("observedGeneration") == model["metadata"]["generation"]
               for c in model.get("status", {}).get("conditions", [])):
        parser.error("wait for managed-demo Ready=True before running this test")
    before = summary(service)
    print("Before:", before["uid"], before["cluster_ip"], flush=True)
    start = time.monotonic()
    started = datetime.now(timezone.utc).isoformat()
    print(kubectl("delete", "service", CHILD, "--wait=false").strip(), flush=True)
    after = None
    verified = False
    try:
        while time.monotonic() - start < args.timeout:
            candidate = get("service", CHILD)
            if restored(candidate, before, model):
                after = summary(candidate)
                verified = True
                print("Recreated:", after["uid"], after["cluster_ip"], flush=True)
                break
            time.sleep(0.25)
    except (KeyboardInterrupt, subprocess.SubprocessError) as exc:
        print("Observation interrupted:", type(exc).__name__, flush=True)
    report = {
        "started_at_utc": started,
        "context": "kind-inference-fleet",
        "namespace": "default",
        "modeldeployment": MODEL,
        "service": CHILD,
        "before": before,
        "after": after,
        "verified_service_recovery": verified,
        "observation_seconds": round(time.monotonic() - start, 3),
        "methodology": "Delete the owned demo Service and poll its replacement; verify new UID, owner and matching selector and ports. Elapsed time includes kubectl and polling overhead, not customer request downtime.",
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as f:
        json.dump(report, f, indent=2)
        f.write("\n")
    print("Service recreation verified:", verified)
    print("Evidence:", args.output)
    return 0 if verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
