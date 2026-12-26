# Restore test

`volsync-system/restoretest` proves that VolSync backups restore to readable data. A backup that
reports `Successful` only proves the mover ran; this test proves the data comes back.

## What it does

A weekly CronJob (Sunday 03:00) picks a quarter of the apps, by a hash of `namespace/app`, so each app
is tested about once a month. For each app and each repository (R2 restic and NFS Kopia) it:

1. Copies the app's live ReplicationDestination (`<app>-dst` or `<app>-nfs-dst`) as
   `rt-<app>[-nfs]-<run>`, with a fresh manual trigger; per-run names let a manual run overlap
   the weekly one. This is the same restore path a
   disaster recovery uses: mover restore, VolumeSnapshot, PVC populated from it.
2. Creates a PVC from it, with the app's capacity and storage class.
3. Mounts that PVC read-only in a verify pod running as the mover's user, reads every byte of every
   file, and runs `pragma quick_check` on every SQLite database (on a private copy, so a `-wal` is
   replayed as the app would replay it).
4. Deletes the scratch objects. A **failed** target's objects are kept for inspection when a restored volume exists (a
   restore that never finished is deleted so its mover stops); each run
   starts by deleting any scratch objects older than 7 hours, past the Job's 6-hour deadline, so no
   live run's objects are touched.

A target fails when the restore does not succeed, the volume does not mount (ceph-csi runs `fsck`
first), the volume is empty, a read returns an I/O error, or any SQLite check is not `ok`. A file
counts as SQLite if its header still shows SQLite's shape, so a damaged header is checked rather
than skipped. A database over 4GiB with a non-empty `-wal` or `-journal` fails as unverifiable, because it is
checked in place and an immutable read would skip the WAL; test such an app by hand. The Job
exits non-zero if any target fails. A file the verify pod, running as the mover's user, cannot read
also fails the target: the mover read it to back it up, so the restore should have kept that
access.

An empty restore passes only when both sides agree there was nothing to restore. The restore's
own log shows it selected no snapshot (`No eligible snapshots found`, or Kopia's listing of other
snapshots, which it prints only then), and the app's ReplicationSource for the same repository
logged `Directory is empty skipping backup` on its last run. The log line names that source. An
empty volume restored from a real snapshot, a source that took a snapshot, or no matching source
still fails.

An FTS3 or FTS4 table built with an app's own tokenizer (Thunderbird's `mozporter`) cannot be
opened by the verify pod's SQLite. The check then removes that virtual table from the private
copy's schema and runs `quick_check` again, which still reads every page of its index data. The
database passes with a `note` line in the log naming the table. Any other error, including FTS5
tables, which report only a generic error, still fails.

Volumes over 50Gi are skipped and listed in the log; test them by hand (below).

## Alerts

- `VolsyncRestoreTestFailed`: the latest Job failed. Its log's `FAILED` lines name each target and
  the reason.
- `VolsyncRestoreTestStale`: no run has passed in 8 days.

## Running it by hand

Create a Job from the CronJob and override the environment:

```sh
kubectl -n volsync-system create job rt-manual --from=cronjob/restoretest --dry-run=client -o json \
  | jq '.spec.template.spec.containers[0].env += [{"name":"ONLY","value":"custom/sleeper,media/plex"}]' \
  | kubectl apply -f -
kubectl -n volsync-system logs -f job/rt-manual
```

| Variable | Default | Meaning |
| --- | --- | --- |
| `ONLY` | unset | Comma-separated `ns/app`; ignores the shard and the size cap |
| `SHARD` | this ISO week mod `SHARDS` | A shard number, or `all` |
| `REPOS` | `r2,nfs` | Which repositories to test |
| `MAX_CAPACITY_GI` | `50` | Skip larger volumes unless named in `ONLY` |
| `CONCURRENCY` | `3` | Restores in flight at once |
| `KEEP_FAILED` | `true` | Keep a failed target's PVC and ReplicationDestination |

## Why it exists

On 2026-11-08, eleven apps moved into the `custom` namespace and their new PVCs restored from R2.
Five SQLite apps then read zeroed b-tree pages, sleeper's app logged `database disk image is
malformed` a minute after starting, and sleeper's volume later failed `fsck`. File sizes, volume
usage and HTTP checks all looked normal, so the damage surfaced an hour later through a metrics
endpoint, not through any check.

Restoring the same restic snapshots straight from R2 afterwards gave byte-identical, clean data,
including the backups taken *from* the damaged volumes after the restore. A repeat of the full
VolSync restore path into a scratch PVC was also clean. The data in the repositories was sound;
the damage appeared on the live restored volumes, and its cause is not yet known. The kernel logged
`ext4_dx_csum_verify` directory-checksum errors on one restored volume. Running the real restore
path every week, with a check that can fail, is how a recurrence gets caught.

## Postgres dumps

`database/postgres18-restoretest` covers the Postgres dumps, which VolSync does not hold. Every
Sunday at 04:30 it starts a throwaway server in the pod, lists the live databases, and loads each
one's newest hourly dump. A database fails if it has no dump from the last six hours, the dump is
cut short, any statement in it errors, or it restores fewer than half the live database's tables.
A table count that is not a plain number also fails: on the live side it stops the run before any
restore, on the restored side it fails that database.
Nothing is written to the live cluster or the dump share. An init container reads the live server;
the container that loads the dumps never holds the database password. The script's own queries run
with `search_path` fixed to `pg_catalog`. A network policy keeps the pod's egress inside the cluster.

It does not test the Barman base backups and WAL that point-in-time recovery needs, or the copy
in R2.

- `PostgresRestoreTestFailed`: the latest Job failed. Its log's `FAILED` lines name each database.
- `PostgresRestoreTestStale`: no run has passed in 8 days.

```sh
kubectl -n database create job postgres18-restoretest-manual --from=cronjob/postgres18-restoretest
kubectl -n database logs -f job/postgres18-restoretest-manual
```

Avoid starting it in the first minute of an hour, while the dump job is writing.
