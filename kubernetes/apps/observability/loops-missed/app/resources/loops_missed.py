#!/usr/bin/env python3
"""Records every scheduled loop run that never started.

Each loop's prompt in the loops repository carries its schedule
(Schedule: `<cron>` (UTC)). A due time with no start record from that loop
within START_SLACK becomes one `event: missed` record in VictoriaLogs, which
the loops rules count and alert on. A refused or never-fired cloud run writes
nothing of its own, so this is the only place it shows.

Env: VLOGS_URL; files /secrets/LOOPS_REPO (owner/name) and /secrets/GITHUB_TOKEN. `--selftest` runs the checks.
"""

import datetime as dt
import io
import json
import os
import re
import sys
import tarfile
import urllib.parse
import urllib.request

UTC = dt.timezone.utc
EARLY = dt.timedelta(minutes=10)  # a run may start a little before its minute
START_SLACK = dt.timedelta(minutes=50)  # cloud runs start within a few minutes; 50 leaves room
LOOKBACK = dt.timedelta(hours=24)
SCHEDULE = re.compile(r"Schedule:\s*`([^`]+)`")
BOUNDS = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 6)]


def field(text, lo, hi):
    """Expands one cron field into the set of values it allows."""
    out = set()
    for part in text.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (int(x) for x in rng.split("-"))
        else:
            a = b = int(rng)
        out.update(range(a, b + 1, int(step) if step else 1))
    return out


def parse_cron(expr):
    """Returns the five value sets and whether day-of-month and weekday are restricted."""
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"not a 5-field cron: {expr!r}")
    sets = [field(p, lo, hi) for p, (lo, hi) in zip(parts, BOUNDS)]
    sets[4] = {d % 7 for d in sets[4]}  # 7 is Sunday too
    return sets, parts[2] != "*", parts[4] != "*"


def due_times(expr, start, end):
    """Yields every due time of the cron expression from start to end, inclusive."""
    (mins, hours, doms, months, weekdays), dom_set, weekday_set = parse_cron(expr)
    t = start.replace(second=0, microsecond=0)
    if t < start:
        t += dt.timedelta(minutes=1)
    while t <= end:
        if t.hour in hours and t.month in months:
            dom_ok, weekday_ok = t.day in doms, (t.weekday() + 1) % 7 in weekdays
            day_ok = (dom_ok or weekday_ok) if dom_set and weekday_set else (dom_ok and weekday_ok)
            if day_ok:
                for m in sorted(mins):
                    d = t.replace(minute=m)
                    if start <= d <= end:
                        yield d
        t = t.replace(minute=0) + dt.timedelta(hours=1)


def missed(expr, starts, recorded, floor, now):
    """Due times in the window with no start near them and no missed record yet."""
    out = []
    for d in due_times(expr, max(now - LOOKBACK, floor), now - START_SLACK):
        if any(d - EARLY <= s <= d + START_SLACK for s in starts):
            continue
        if d not in recorded:
            out.append(d)
    return out


def ts(text):
    """Parses an RFC 3339 time as UTC."""
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC)


def iso(t):
    """Formats a UTC time as RFC 3339 to the second."""
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def schedules(repo, token):
    """{loop: cron} from the repository's prompts: one API call (the tarball)."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/tarball",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "loops-missed"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    out = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        for m in tar.getmembers():
            p = m.name.split("/")
            if m.isfile() and len(p) == 4 and p[1] == "loops" and p[3] == "prompt.md":
                fh = tar.extractfile(m)
                found = fh and SCHEDULE.search(fh.read().decode())
                if found:
                    out[p[2]] = found.group(1).strip()
    if not out:
        raise RuntimeError("no loop schedules found in the repository")
    return out


def prompt_changed(repo, token, loop):
    """When the loop's prompt, which holds its schedule, was last changed."""
    path = urllib.parse.quote(f"loops/{loop}/prompt.md")
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/commits?path={path}&per_page=1",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "loops-missed"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return ts(json.load(r)[0]["commit"]["committer"]["date"])


def query(base, q):
    """Runs a LogsQL query and returns its JSON lines."""
    body = urllib.parse.urlencode({"query": q}).encode()
    with urllib.request.urlopen(f"{base}/select/logsql/query", body, timeout=60) as r:
        return [json.loads(line) for line in r.read().decode().splitlines() if line]


def main():
    """Checks every live loop and writes one record per newly missed run."""
    base, now = os.environ["VLOGS_URL"].rstrip("/"), dt.datetime.now(UTC)
    with open(os.environ.get("GITHUB_TOKEN_FILE", "/secrets/GITHUB_TOKEN"), encoding="utf-8") as f:
        token = f.read().strip()
    with open(os.environ.get("LOOPS_REPO_FILE", "/secrets/LOOPS_REPO"), encoding="utf-8") as f:
        repo = f.read().strip()
    crons = schedules(repo, token)
    live = {
        r["loop"]: r
        for r in query(
            base,
            '_time:28d {app="loops"} event:in(start,retire) | stats by (loop) '
            "min(_time) if (event:=start) as first, max(_time) if (event:=start) as last, "
            "max(_time) if (event:=retire) as retired",
        )
    }
    recent = query(
        base,
        '_time:2d {app="loops"} event:in(start,missed) | fields _time, loop, event, due',
    )
    lines = []
    for loop, expr in sorted(crons.items()):
        r = live.get(loop) or {}
        if not r.get("last") or (r.get("retired") and ts(r["retired"]) > ts(r["last"])):
            continue  # never ran in 28 days (LoopStale's job) or retired
        mine = [x for x in recent if x.get("loop") == loop]
        starts = [ts(x["_time"]) for x in mine if x.get("event") == "start"]
        done = {ts(x["due"]) for x in mine if x.get("event") == "missed" and x.get("due")}
        late = missed(expr, starts, done, ts(r["first"]), now)
        if late:
            # A new schedule says nothing about the hours before it. Asked only when a run looks missed.
            changed = prompt_changed(repo, token, loop)
            late = [d for d in late if d >= changed]
        for d in late:
            lines.append(
                {
                    "app": "loops",
                    "loop": loop,
                    "event": "missed",
                    "due": iso(d),
                    "_time": iso(now),
                    "summary": f"missed: no start for the run due {iso(d)} ({expr} UTC)",
                }
            )
    if lines:
        req = urllib.request.Request(
            f"{base}/insert/jsonline?_stream_fields=app,loop&_msg_field=summary&_time_field=_time",
            data="".join(json.dumps(x) + "\n" for x in lines).encode(),
            headers={"Content-Type": "application/stream+json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            if resp.status != 200:
                raise RuntimeError(f"insert answered HTTP {resp.status}")
    for x in lines:
        print(x["summary"].replace("missed:", f"missed {x['loop']}:"))
    print(f"checked {len(crons)} schedules, {len(lines)} newly missed")


def selftest():
    """Checks the cron expansion and the missed-run rule."""
    t = ts
    got = list(due_times("7 8,12,16 * * *", t("2026-12-07T00:00:00Z"), t("2026-12-07T23:59:00Z")))
    assert [iso(d) for d in got] == [
        "2026-12-07T08:07:00Z",
        "2026-12-07T12:07:00Z",
        "2026-12-07T16:07:00Z",
    ], got
    assert (
        len(
            list(
                due_times(
                    "41 7-21/2 * * *",
                    t("2026-12-07T00:00:00Z"),
                    t("2026-12-07T23:59:00Z"),
                )
            )
        )
        == 8
    )
    assert len(list(due_times("12 */6 * * *", t("2026-12-07T00:00:00Z"), t("2026-12-07T23:59:00Z")))) == 4
    assert len(list(due_times("5 * * * 1", t("2026-12-06T00:00:00Z"), t("2026-12-07T23:59:00Z")))) == 24  # Monday only
    now = t("2026-12-07T13:30:00Z")
    starts = [t("2026-12-06T16:08:00Z"), t("2026-12-07T08:09:30Z")]  # 12:07 did not run
    assert missed("7 8,12,16 * * *", starts, set(), t("2026-12-01T00:00:00Z"), now) == [t("2026-12-07T12:07:00Z")]
    assert not missed(
        "7 8,12,16 * * *",
        starts,
        {t("2026-12-07T12:07:00Z")},
        t("2026-12-01T00:00:00Z"),
        now,
    )
    assert missed("7 8,12,16 * * *", starts, set(), t("2026-12-07T10:00:00Z"), now) == [t("2026-12-07T12:07:00Z")]
    assert not missed("7 8,12,16 * * *", starts, set(), t("2026-12-07T12:30:00Z"), now)  # before the loop existed
    assert not missed("7 13 * * *", [], set(), t("2026-12-01T00:00:00Z"), now)  # not yet past the slack
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    else:
        main()
