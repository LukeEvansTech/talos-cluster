# KB-059: A hung par2/unrar/7z helper stalls the entire SABnzbd queue

**Status:** Resolved for unrar and 7z (#5466). Since SABnzbd 5.2.0 a stalled par2 repair raises an alert
and needs a manual restart.

## Symptom

SABnzbd's post-processing queue stops advancing. Downloads keep completing and queuing for
post-processing, but nothing finishes it. On 2026-09-26 a par2 repair spun on one CPU core for
about 30 hours without reading a byte, while roughly 3,800 downloaded jobs waited behind it.

## par2 since SABnzbd 5.2.0

SABnzbd 5.2.0 runs par2 inside its own Python process instead of starting a `par2` helper, so there
is no process for the watchdog to measure or kill, and its `par2` match was removed. All ten kills
logged between 2026-09-29 and 2026-10-08 were `par2`. Whether the in-process repair can stall the same
way is not known. `resources/housekeeping.py` reads the job's status line once a minute and logs
`repair stalled` once a job has sat in `Repairing` or `Verifying` with the same line for 30 minutes;
the `SabnzbdRepairStalled` vmalert rule fires on that log line. When it fires,
check for a helper first, because `Verifying` also covers RAR checks:
`kubectl -n downloads exec deploy/sabnzbd -c app -- sh -c 'cat /proc/[0-9]*/comm' | grep -E '^(unrar|7z)'`.
If that prints a name, leave it to the watchdog. If it prints nothing, check that SABnzbd is not still
reading: `Verifying` moves only once per file, so one very large file on slow storage looks the same.
Run `kubectl -n downloads exec deploy/sabnzbd -c app -- sh -c 'cat /proc/[0-9]*/io' | grep rchar` twice
a minute apart. If no counter grows by more than a few MB, restart the pod:
`kubectl -n downloads rollout restart deploy/sabnzbd`. Nothing restarts it automatically: an
in-process repair cannot be stopped without stopping SABnzbd. The history is H-25 in the
[hardening backlog](../../operations/hardening-backlog.md).

The sections below describe 5.1.3, where par2 was still a separate process.

## Cause

SABnzbd post-processes one job at a time and puts no timeout on the external helpers (par2,
unrar, 7z) it shells out to. A single helper that hangs, rather than crashing or exiting, stalls
every job queued behind it indefinitely.

SABnzbd's own `mode=cancel_pp` API cannot be used to recover from this: `PostProcessor.cancel_pp`
(checked against 5.1.3 and 5.2.0) returns after checking only the first job in its list, so it
misses the active job whenever another job is ahead of it in the queue.

No existing tool in this repository covered the gap. decluttarr (already deployed) deliberately
skips completed downloads. Cleanuparr is torrent-only.

## Fix

`resources/pp-watchdog.sh`, run in the background inside the SABnzbd app container (`catatonit --
sh -c "/pp-watchdog/pp-watchdog.sh & exec /entrypoint.sh"`), watches `rchar + wchar` from
`/proc/<pid>/io` for every `unrar`/`7z` process (and `par2`, before 5.2.0) once a minute. A helper whose counters
have advanced less than 16 MiB in 30 minutes gets `SIGTERM`; one that survives 5 more minutes gets
`SIGKILL`. The floor matters: a hung `par2` seen on 2026-09-28 sat at 97% CPU for 2 hours while
still reading about 0.5 MB every few minutes, so a "no I/O at all" rule never fired. A healthy
repair reads hundreds of MB a minute.
SABnzbd then fails that one job, the arr blocklists the release and searches again, and
post-processing moves on to the next job.

Every `SIGTERM`/`SIGKILL` is also appended to `/config/pp-watchdog-kills.log` on the SABnzbd
config volume, trimmed to its newest 500 lines once it passes 1,000. Under a busy queue the
container log rotates within about an hour, so `kubectl logs` alone loses a kill long before
anyone looks for it. Read it with
`kubectl -n downloads exec deploy/sabnzbd -c app -- tail /config/pp-watchdog-kills.log`.

A helper blocked _reading_ a pipe is left alone: that's Direct Unpack's `unrar` waiting for
SABnzbd to hand it the next volume, not a hang. `unrar` blocked _writing_ a pipe is the
[sabnzbd/sabnzbd#3638](https://github.com/sabnzbd/sabnzbd/issues/3638) hang, and is killed.

## Why a background process, not a sidecar

A sidecar container would need `shareProcessNamespace` to see the helper processes at all. That
setting also lets every other container in the pod see this one's environment, including
`gluetun-webui`, which runs as the same uid. `gluetun-webui` would then be able to read SABnzbd's
API key and the gluetun sidecar's WireGuard key. Running the watchdog as a background process
inside the SABnzbd container itself avoids sharing the pod's process namespace at all.

## References

- Fix: #5466.
- [sabnzbd/sabnzbd#3638](https://github.com/sabnzbd/sabnzbd/issues/3638): the pipe-write hang the
  watchdog's read/write pipe distinction exists for.
