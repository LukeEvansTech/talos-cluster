# macOS runner monitoring

## Purpose

The macOS runner host is a rack Mac outside the cluster that runs the self-hosted GitHub Actions
runners for the iOS app repositories. `kubernetes/apps/observability/macrunner` scrapes its
node-exporter over a plain LAN address and provisions its alerts. Nothing runs in the cluster for
it, so the Flux Kustomization is CR-only with `wait: false`.

## How it is wired

- **On the Mac:** node-exporter runs as a launchd daemon on `:9100`, declared in the Mac's own
  configuration repository. It runs unprivileged; the Darwin collectors need no root.
- **In the cluster:** the `macrunner-node` ScrapeConfig targets `${MAC_RUNNER_ADDR}:9100`. The
  address is a `cluster-secrets` key, real value in the `cluster-secrets` 1Password item, with a
  TEST-NET-1 placeholder in Git (see [components](components.md)).
- `node_uname_info` is dropped at scrape time for the same reason as on the
  [NUT appliance](nut-appliance.md): unscoped ceph-mixin alerts join on it.

## Alerts

| Alert | Fires when | Why this threshold |
| ----- | ---------- | ------------------ |
| `MacRunnerDown` | no successful scrape for 15 minutes | a macOS update restart is back within a few minutes |
| `MacRunnerDiskFillHigh` | the data volume is over 85% full for 30 minutes | runner work folders, DerivedData and simulator runtimes all land there |
| `MacRunnerRebootLoop` | more than two boots in an hour | a restart loop answers scrapes between boots, so `up` alone misses it |

The data volume is selected by `mountpoint="/System/Volumes/Data"`. On macOS `/` is the sealed,
read-only system volume and never fills, so a rule keyed on `/` would be useless.

## What this does not cover

- **Runner health.** A runner process that is crash-looping, or registered but unable to open a
  session, leaves the host metrics normal. node-exporter has no process collector on Darwin.
  Jobs that sit queued are the visible symptom.
- **A dashboard.** The upstream node-exporter dashboards assume Linux metric names; none is
  provisioned here.

## If the host is down

iOS CI jobs queue until it returns. Deleting a repository's `MAC_RUNNER` Actions variable sends
that repository's next run to the hosted runner instead.
