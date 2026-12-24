#!/usr/bin/env python3
"""Fail if a Deployment can start a new pod while the old one holds a ReadWriteOnce claim.

A rolling update starts the new pod first. When the claim attaches to one node only and the new
pod lands on another, it waits for a volume the old pod keeps until the new one is Ready, and the
rollout never finishes.

This reads rendered manifests, not values: app-template already defaults to Recreate, so a
HelmRelease with no `strategy` is usually fine, and charts that default to RollingUpdate name the
setting differently. A Deployment passes with `Recreate`, or with `maxSurge: 0`, which stops the
old pod without waiting for the new one to be Ready. Use maxSurge on a Deployment that already
exists with a rolling update: server-side apply cannot switch it to Recreate while the defaulted
rollingUpdate block is there.

It looks at one Deployment at a time. Two that share a claim also need pod affinity, as NetBox has.

Run locally:
  flate build all --path kubernetes/flux/cluster --allow-missing-kinds Secret,ConfigMap > rendered.yaml
  python3 .github/scripts/check_rwo_rollout.py rendered.yaml
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml  # pylint: disable=import-error  # on the runner image; not in the linter's env

SHARED = {"ReadWriteMany", "ReadOnlyMany"}
# Some CRD enums hold a bare `=`, which the safe loader refuses.
LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
LOADER.add_constructor("tag:yaml.org,2002:value", lambda _loader, node: node.value)


def stops_first(strategy: dict) -> bool:
    """True when the old pod stops without waiting for a new one to be Ready."""
    if strategy.get("type") == "Recreate":
        return True
    return str((strategy.get("rollingUpdate") or {}).get("maxSurge")) in ("0", "0%")


def problems(docs: list[dict]) -> tuple[list[str], int]:
    """Return the failing Deployments and how many Deployments mount a single-node claim."""
    modes = {
        (d["metadata"].get("namespace"), d["metadata"]["name"]): set(d["spec"].get("accessModes") or [])
        for d in docs
        if d.get("kind") == "PersistentVolumeClaim"
    }
    found: list[str] = []
    checked = 0
    for doc in docs:
        if doc.get("kind") != "Deployment":
            continue
        namespace = doc["metadata"].get("namespace")
        name = f"{namespace}/{doc['metadata']['name']}"
        volumes = doc["spec"]["template"]["spec"].get("volumes") or []
        claims = {v["persistentVolumeClaim"]["claimName"] for v in volumes if v.get("persistentVolumeClaim")}
        # A claim missing from the render has unknown access modes, so it counts as single-node.
        single = sorted(c for c in claims if not modes.get((namespace, c), set()) & SHARED)
        if not single:
            continue
        checked += 1
        if not stops_first(doc["spec"].get("strategy") or {}):
            found.append(f"{name}: rolling update on single-node claim {', '.join(single)}")
    return found, checked


def main() -> int:
    """Check one rendered file; print a count on a pass so it is provably not empty."""
    text = Path(sys.argv[1]).read_text(encoding="utf-8")
    found, checked = problems([d for d in yaml.load_all(text, Loader=LOADER) if d])
    for problem in found:
        print(f"::error::{problem}; set strategy Recreate or rollingUpdate.maxSurge: 0")
    if not checked:
        print("::error::no Deployment with a single-node claim in the render; the check read nothing")
        return 1
    print(f"rwo-rollout: {checked} Deployments with a single-node claim, {len(found)} failing")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
