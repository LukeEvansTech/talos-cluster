# Docker-estate backup alerting

## Purpose

`kubernetes/apps/observability/docker-backup` is a CR-only Kustomization: it owns five
PrometheusRule alerts and scrapes nothing itself. Several Docker hosts outside the cluster each run
their own backup job, push to an offsite destination, and publish run metrics through a
node-exporter textfile collector that each host's own scrape config in this repository covers.
This directory exists solely to alert on those metrics.

## Design

Every alert here pages: Alertmanager's root route sends every severity to Pushover, so `warning`
is not a quiet tier. Each alert is a boolean about something that either worked or did not, rather
than a threshold on a continuous signal. That mirrors a lesson from the seedbox rules
(`docs/docs/apps/seedbox.md`): a threshold calibrated against a live metric like iowait can drift
into the normal working band, while a boolean about success keeps meaning the same thing regardless
of how the system happens to be behaving right now.

The alerts fire on the absence of success, not the presence of errors, because that is how backup
systems actually fail: a removed container, an expired credential, or a script that never runs
writes no error event at all.

## Alert notes

- `DockerBackupStale` keeps alerting even after the backup container is gone, because it reads a
  textfile written to disk rather than a live process, and that file simply stops advancing.
- `DockerBackupMetricsMissing` uses one `absent()` selector per box and tier, plus one for the NAS
  source snapshot. A bare `absent()` fires only once every box has stopped, and a per-box one stays
  quiet while the box's other tier still reports. The NAS has no `nfs` tier. Adding a box or a tier
  means adding its selector here, after its first scheduled run has produced the series.
- No alert covers `restic_backup_duration_seconds` yet. The dataset is small enough today that a
  run takes seconds, so any duration threshold chosen now would be a guess; revisit if growth ever
  makes a slow-backup problem plausible.

See [KB-064](../troubleshooting/kb/064-docker-backup-frozen-nas-snapshot-silent-success.md) for the
incident behind the two source-freshness alerts.
