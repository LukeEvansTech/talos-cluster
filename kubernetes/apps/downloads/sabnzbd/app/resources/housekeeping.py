#!/usr/bin/env python3
"""SABnzbd housekeeping: report stalled repairs, prune old NZB backups, resume paused jobs."""

import json
import os
import time
import urllib.parse
import urllib.request

BACKUP_DIR = "/config/nzb_backup"
KEEP_SECONDS = 180 * 86400
INTERVAL_SECONDS = 3600
CHECK_SECONDS = 60
STALL_SECONDS = 1800


def log(text):
    """Print one timestamped line."""
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} housekeeping: {text}", flush=True)


def prune():
    """Delete NZB backups older than KEEP_SECONDS."""
    cutoff = time.time() - KEEP_SECONDS
    removed = 0
    with os.scandir(BACKUP_DIR) as entries:
        for entry in entries:
            if not entry.name.endswith(".nzb.gz") or not entry.is_file(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                os.unlink(entry.path)
                removed += 1
    if removed:
        log(f"removed {removed} NZB backups older than {KEEP_SECONDS // 86400} days")


def api(**params):
    """Call the local SABnzbd API and return its JSON."""
    query = urllib.parse.urlencode({"output": "json", "apikey": os.environ["SABNZBD__API_KEY"], **params})
    url = f"http://localhost:{os.environ['SABNZBD__PORT']}/api?{query}"
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def resume_paused():
    """Resume individually paused jobs that SABnzbd has not flagged."""
    # SABnzbd pauses a job whose file records it cannot read after a restart, and never resumes it.
    # A label marks a job it paused on purpose: encrypted, unwanted, duplicate, too large.
    for job in api(mode="queue", limit=0)["queue"]["slots"]:
        if job["status"] == "Paused" and not job["labels"]:
            api(mode="queue", name="resume", value=job["nzo_id"])
            log(f"resumed {job['filename']}")


def stalled(slots, seen, now):
    """Return the jobs in slots whose status line has not changed for STALL_SECONDS; seen is the memory."""
    lines = {job["nzo_id"]: (job["status"], job["action_line"]) for job in slots}
    for nzo_id in set(seen) - set(lines):
        del seen[nzo_id]
    for nzo_id, line in lines.items():
        if nzo_id not in seen or seen[nzo_id][0] != line:
            seen[nzo_id] = (line, now)
    return [job for job in slots if now - seen[job["nzo_id"]][1] >= STALL_SECONDS]


def report_stalled(seen):
    """Log every repair that has stopped making progress; vmalert's SabnzbdRepairStalled reads the line."""
    # par2 runs inside SABnzbd since 5.2.0, so pp-watchdog.sh has no process to measure.
    slots = api(mode="history", status="Repairing,Verifying")["history"]["slots"]
    for job in stalled(slots, seen, time.monotonic()):
        log(f"repair stalled: {job['nzo_id']} unchanged for {STALL_SECONDS // 60}m at {job['action_line']!r}")


def run(task, *args):
    """Run one task; a failure is logged and never ends the loop."""
    try:
        task(*args)
    except Exception as error:  # pylint: disable=broad-exception-caught
        log(f"{task.__name__} failed: {type(error).__name__}")


def main():
    """Check for stalled repairs every minute and do the rest hourly."""
    seen = {}
    while True:
        for _ in range(INTERVAL_SECONDS // CHECK_SECONDS):
            time.sleep(CHECK_SECONDS)
            run(report_stalled, seen)
        run(prune)
        run(resume_paused)


if __name__ == "__main__":
    main()
