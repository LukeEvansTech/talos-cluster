#!/usr/bin/env python3
"""Hourly SABnzbd housekeeping: prune old NZB backups and resume paused jobs."""

import json
import os
import time
import urllib.parse
import urllib.request

BACKUP_DIR = "/config/nzb_backup"
KEEP_SECONDS = 180 * 86400
INTERVAL_SECONDS = 3600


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


while True:
    time.sleep(INTERVAL_SECONDS)
    for task in (prune, resume_paused):
        try:
            task()
        except Exception as error:  # pylint: disable=broad-exception-caught
            log(f"{task.__name__} failed: {type(error).__name__}")
