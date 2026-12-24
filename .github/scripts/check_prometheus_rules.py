#!/usr/bin/env python3
"""Validate every PrometheusRule with promtool and run the alert unit tests.

Three checks:
  - `promtool check rules` over the spec of every PrometheusRule in kubernetes/,
    which catches a PromQL syntax error before Flux applies it.
  - `promtool test rules` over each file in .github/scripts/tests/prometheus/.
    A test's rule_files name PrometheusRule manifests by repository path; they
    are rewritten to the extracted specs, so the test reads the real rule.
  - A rule comparing smartctl_* series over time (a range or offset) must key
    by serial_number. The device letter (sdac) moves on a reboot, so a rule
    keyed by it compares one disk with another: TrueNASDiskReallocatedSectorsGrowing
    pushed for two unchanged disks on 2026-12-05 until it was keyed by serial.

Both see the rules as Prometheus will after Flux postBuild: `$${VAR}` becomes
`${VAR}`, and a bare `${VAR}` (a cluster-secrets value) becomes a placeholder.

The alerts this exists for went wrong on series shape, not syntax: a counter
that appears at its first event, which increase() never counts, and a quiet
restart. A test should feed both shapes; see tests/prometheus/litellm.yaml.
One series with a gap (a scrape outage, a reboot) is one input_series line with
`_` steps: promtool accepts two lines with the same labels without complaint,
and the test then no longer feeds the shape it claims.

promtool's test engine caps the samples one query may load, far below a live
Prometheus. A rule over a multi-day window ([7d] or a [7d:5m] subquery) can
fail a test with "query processing would load too many samples": coarsen the
subquery step or give each case its own test group with fewer series; see
tests/prometheus/truenas-disk-temperature.yaml.

When vmalert-tool is on PATH each test also runs through `vmalert-tool unittest`
and a different outcome is reported without failing the run: MetricsQL
increase() and rate() count the sample before the window and do not
extrapolate, so an alert can pass here and behave differently in vmalert.

Run locally (the command the pre-commit hook runs; PyYAML is not in mise):
  mise x -- env -u VIRTUAL_ENV uv run -q --no-project --with pyyaml \
    python3 .github/scripts/check_prometheus_rules.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yaml  # pylint: disable=import-error  # on the runner image; not in the linter's env

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / ".github/scripts/tests/prometheus"
SUBST = re.compile(r"(?<!\$)\$\{[A-Z0-9_]+\}")
OVER_TIME = re.compile(r"\]|\boffset\b")


def rule_manifests() -> list[str]:
    """Tracked files under kubernetes/ holding a PrometheusRule."""
    out = subprocess.run(
        ["git", "grep", "-l", "-E", "^kind: PrometheusRule$", "--", "kubernetes/"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(out.split())


def extract(manifest: str, dest: Path) -> Path:
    """Write the manifest's rule groups as a plain Prometheus rule file, as Flux would render them."""
    text = (ROOT / manifest).read_text(encoding="utf-8")
    text = SUBST.sub("FLUX_SUBSTITUTED", text).replace("$${", "${")
    docs = [d for d in yaml.safe_load_all(text) if d and d.get("kind") == "PrometheusRule"]
    out = dest / (manifest.replace("/", "__"))
    out.write_text(encoding="utf-8", data=yaml.safe_dump({"groups": [g for d in docs for g in d["spec"]["groups"]]}))
    return out


def smart_by_device(rule_file: Path) -> list[str]:
    """Rules comparing smartctl_* series over time without keying by serial_number."""
    groups = yaml.safe_load(rule_file.read_text(encoding="utf-8"))["groups"]
    return [
        r.get("alert") or r.get("record")
        for g in groups
        for r in g["rules"]
        if "smartctl_" in r["expr"] and OVER_TIME.search(r["expr"]) and "serial_number" not in r["expr"]
    ]


def promtool_ok(*args: str) -> bool:
    """Run promtool, printing its output only on failure: a clean run lists 50+ files."""
    res = subprocess.run(["promtool", *args], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        print(res.stdout + res.stderr, file=sys.stderr)
    return res.returncode == 0


def metricsql_differs(test: Path) -> bool:
    """True when vmalert-tool fails a test promtool passed."""
    try:
        res = subprocess.run(
            ["vmalert-tool", "unittest", "--disableAlertgroupLabel", f"--files={test}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        print(f"vmalert-tool timed out: {test.name}", file=sys.stderr)
        return True
    if res.returncode != 0:
        print(res.stdout + res.stderr, file=sys.stderr)
    return res.returncode != 0


def run_test(test: Path, extracted: dict[str, Path], dest: Path) -> tuple[bool, bool]:
    """Run one test file against the extracted rules: (passed, vmalert-tool disagrees)."""
    spec = yaml.safe_load(test.read_text(encoding="utf-8"))
    missing = [r for r in spec["rule_files"] if r not in extracted]
    if missing:
        print(f"{test.name}: rule_files not a PrometheusRule manifest: {missing}", file=sys.stderr)
        return False, False
    spec["rule_files"] = [str(extracted[r]) for r in spec["rule_files"]]
    rewritten = dest / test.name
    rewritten.write_text(encoding="utf-8", data=yaml.safe_dump(spec))
    if not promtool_ok("test", "rules", str(rewritten)):
        print(f"failed: {test.relative_to(ROOT)}", file=sys.stderr)
        return False, False
    return True, bool(shutil.which("vmalert-tool")) and metricsql_differs(rewritten)


def main() -> int:
    """Check every rule file, then run each test against the extracted rules."""
    if not shutil.which("promtool"):
        print("promtool not found; run via `mise x --` or install prometheus", file=sys.stderr)
        return 2
    failed = False
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        extracted = {m: extract(m, dest) for m in rule_manifests()}
        failed |= not promtool_ok("check", "rules", *map(str, extracted.values()))
        for manifest, rule_file in extracted.items():
            if bad := smart_by_device(rule_file):
                print(f"{manifest}: key these by serial_number, not device: {bad}", file=sys.stderr)
                failed = True

        tests = sorted(TESTS.glob("*.yaml"))
        # Four, not cpu_count(): a container limited to four CPUs still sees every core of its node.
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda test: run_test(test, extracted, dest), tests))
    failed |= not all(ok for ok, _ in results)
    if shutil.which("vmalert-tool"):
        differs = [test.name for test, (_, differ) in zip(tests, results) if differ]
        print(f"vmalert-tool: {len(differs)} test files differ from promtool (not blocking): {differs}")
    print(f"{len(extracted)} PrometheusRule manifests checked, {len(tests)} test files run")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
