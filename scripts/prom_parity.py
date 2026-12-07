"""Read-only parity checks between two Prometheus-compatible services, through the kube API proxy.

Each side is `namespace/service:port`. Exit 0 = no differences, 1 = differences, 2 = a side
could not be queried. Run: just kube metrics-parity | alert-parity | dashboard-audit
"""

import argparse
import collections
import concurrent.futures
import json
import re
import subprocess
import sys
import time
import urllib.parse

SIDE = re.compile(r"^[\w.-]+/[\w.-]+:\d+$")
RANGE_VAR = re.compile(r"\$\{?__(?:rate_interval|interval|range)(_ms|_s)?\}?")
RANGE_VALUE = {None: "5m", "_s": "300", "_ms": "300000"}
TEMPLATE_VAR = re.compile(r"\$\{(\w+)(?::[^}]*)?\}|\$(\w+)|\[\[(\w+)(?::[^\]]*)?\]\]")
# label="$var" must become a regex match, or the `.*` replacement is compared literally.
EQUALS_VAR = re.compile(r'(?<![=!~<>])=(\s*"[^"]*(?:\$|\[\[)[^"]*")')


def side(value):
    """Argparse type for a namespace/service:port pair."""
    if not SIDE.match(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not namespace/service:port")
    return value


def get(target, path, **params):
    """GET a path on a service through the kube API proxy and return the parsed JSON."""
    namespace, service = target.split("/")
    url = f"/api/v1/namespaces/{namespace}/services/{service}/proxy{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    out = subprocess.run(["kubectl", "get", "--raw", url], capture_output=True, text=True, check=False)
    if out.returncode:
        raise RuntimeError(f"{target}{path}: {out.stderr.strip()[:300]}")
    return json.loads(out.stdout)


def query(target, expr, when):
    """Instant query; returns the result list."""
    return get(target, "/api/v1/query", query=expr, time=when)["data"]["result"]


def diff_counters(first, second, what):
    """Lines for every key whose count differs between two Counters."""
    lines = []
    for key in sorted(set(first) | set(second), key=str):
        if first[key] != second[key]:
            lines.append(f"{what}: {key} first={first[key]} second={second[key]}")
    return lines


def diff_metrics(counts_a, counts_b, labels_a, labels_b, tolerance):
    """Lines for jobs on one side only, series counts beyond tolerance (%), and label-name differences."""
    lines = []
    for job in sorted(set(counts_a) | set(counts_b)):
        name = job or "(no job)"
        if job not in counts_a or job not in counts_b:
            lines.append(f"job only on {'first' if job in counts_a else 'second'}: {name}")
            continue
        a, b = counts_a[job], counts_b[job]
        if abs(a - b) > max(a, b) * tolerance / 100:
            lines.append(f"series count: {name} first={a} second={b}")
        only_a, only_b = labels_a[job] - labels_b[job], labels_b[job] - labels_a[job]
        if only_a or only_b:
            lines.append(f"label names: {name} only-first={sorted(only_a)} only-second={sorted(only_b)}")
    return lines


def metrics_parity(args, pool):
    """Series count and label names per job, one-sided jobs, and down targets."""
    when = int(time.time()) - 60  # one fixed instant, so two reads of the same store agree
    counts, labels, down = [], [], []
    for target in (args.first, args.second):
        rows = query(target, 'count by (job) ({__name__!=""})', when)
        counts.append({row["metric"].get("job", ""): int(row["value"][1]) for row in rows})
        result = query(target, "count(up == 0)", when)
        down.append(int(result[0]["value"][1]) if result else 0)

        def label_names(job, target=target):
            match = '{__name__=~".+",job=%s}' % json.dumps(job)
            return set(get(target, "/api/v1/labels", **{"match[]": match, "start": when - 300, "end": when})["data"])

        jobs = sorted(counts[-1])
        labels.append(dict(zip(jobs, pool.map(label_names, jobs))))
    lines = diff_metrics(counts[0], counts[1], labels[0], labels[1], args.tolerance)
    if down[0] != down[1]:
        lines.append(f"count(up == 0): first={down[0]} second={down[1]}")
    print(f"jobs: first={len(counts[0])} second={len(counts[1])}")
    print(f"series: first={sum(counts[0].values())} second={sum(counts[1].values())}")
    print(f"count(up == 0): first={down[0]} second={down[1]}")
    return lines


def alert_keys(data):
    """Counter of (alertname, labels, state) from an /api/v1/alerts payload."""
    return collections.Counter(
        (a["labels"].get("alertname", ""), tuple(sorted(a["labels"].items())), a["state"]) for a in data["alerts"]
    )


def rule_keys(data):
    """Counter of (type, name, health) from an /api/v1/rules payload."""
    return collections.Counter((r["type"], r["name"], r["health"]) for g in data["groups"] for r in g["rules"])


def alert_parity(args, pool):
    """Diff active alerts and rule health."""
    # Both sides are read at once: an alert changing state between two reads is a false difference.
    sides = (args.first, args.second)
    alerts = [alert_keys(d["data"]) for d in pool.map(lambda t: get(t, "/api/v1/alerts"), sides)]
    rules = [rule_keys(d["data"]) for d in pool.map(lambda t: get(t, "/api/v1/rules"), sides)]
    print(f"alerts: first={sum(alerts[0].values())} second={sum(alerts[1].values())}")
    print(f"rules: first={sum(rules[0].values())} second={sum(rules[1].values())}")
    return diff_counters(alerts[0], alerts[1], "alert") + diff_counters(rules[0], rules[1], "rule")


def substitute(expr, interval_vars=()):
    """Replace Grafana range variables with 5m and template variables with `.*`."""
    expr = EQUALS_VAR.sub(r"=~\1", expr)
    expr = RANGE_VAR.sub(lambda m: RANGE_VALUE[m.group(1)], expr)
    return TEMPLATE_VAR.sub(lambda m: "5m" if (m.group(1) or m.group(2) or m.group(3)) in interval_vars else ".*", expr)


def flatten(panels):
    """Panels including those nested in collapsed rows."""
    for panel in panels:
        yield panel
        yield from flatten(panel.get("panels", []))


def panel_exprs(panel, interval_vars):
    """(expressions, reasons it cannot be evaluated) for one panel."""
    exprs, reasons = [], []
    if panel.get("libraryPanel") and not panel.get("targets"):
        reasons.append("library panel with no inline targets")
    for target in panel.get("targets", []):
        source = target.get("datasource") or panel.get("datasource")
        # shortcut: a datasource given as a bare name is assumed Prometheus, resolve names if another kind appears.
        kind = source.get("type") if isinstance(source, dict) else None
        if kind not in (None, "prometheus"):
            reasons.append(f"datasource type {kind}")
        elif not target.get("expr"):
            reasons.append("target has no expr")
        else:
            exprs.append(substitute(target["expr"], interval_vars))
    return exprs, reasons


def dashboard_audit(args, pool):
    """Expressions that return data on the first side and nothing on the second."""
    when = int(time.time()) - 60
    for target in (args.first, args.second):
        query(target, "vector(1)", when)  # a dead side must fail the run, not look like empty panels
    found = get(args.grafana, "/api/search", type="dash-db", limit=5000)
    boards = pool.map(lambda d: get(args.grafana, "/api/dashboards/uid/" + d["uid"])["dashboard"], found)
    panels, without_queries = [], 0
    for board in boards:
        variables = board.get("templating", {}).get("list", [])
        interval_vars = {v["name"] for v in variables if v.get("type") == "interval"}
        for panel in flatten(board.get("panels", [])):
            exprs, reasons = panel_exprs(panel, interval_vars)
            if exprs or reasons:
                panels.append((f"{board.get('title')} / {panel.get('title') or panel.get('id')}", exprs, reasons))
            else:
                without_queries += 1

    def probe(target, expr):
        try:
            return bool(query(target, expr, when))
        except RuntimeError as err:
            return str(err)

    unique = sorted({expr for _, exprs, _ in panels for expr in exprs})
    first = dict(zip(unique, pool.map(lambda e: probe(args.first, e), unique)))
    with_data = [expr for expr in unique if first[expr] is True]
    second = dict(zip(with_data, pool.map(lambda e: probe(args.second, e), with_data)))

    lines, unevaluated = [], []
    for name, exprs, reasons in panels:
        reasons = reasons + [first[e] for e in exprs if isinstance(first[e], str)]
        if reasons:
            unevaluated.append(f"not evaluated: {name}: {'; '.join(sorted(set(reasons)))[:300]}")
        for expr in exprs:
            if second.get(expr, True) is not True:
                lines.append(f"missing on second: {name}: {' '.join(expr.split())} ({second[expr] or 'no data'})")
    print("\n".join(unevaluated))
    print(f"dashboards: {len(found)}")
    print(f"panels evaluated: {len(panels) - len(unevaluated)}")
    print(f"panels not evaluated: {len(unevaluated)}")
    print(f"panels without queries (rows, text): {without_queries}")
    print(f"expressions: {len(unique)} unique, {len(with_data)} with data on first")
    return lines


def main():
    """Parse arguments, run one check, exit 1 on differences."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("check", choices=["metrics", "alerts", "dashboards"])
    parser.add_argument("first", type=side)
    parser.add_argument("second", type=side)
    parser.add_argument("--tolerance", type=float, default=1.0, help="series-count tolerance in percent")
    parser.add_argument("--grafana", type=side, default="observability/grafana-service:3000")
    args = parser.parse_args()
    check = {"metrics": metrics_parity, "alerts": alert_parity, "dashboards": dashboard_audit}[args.check]
    try:
        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            lines = check(args, pool)
    except RuntimeError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(2)
    print("\n".join(lines))
    print(f"differences: {len(lines)}")
    sys.exit(1 if lines else 0)


if __name__ == "__main__":
    main()
