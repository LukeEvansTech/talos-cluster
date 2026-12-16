# vmalert

`kubernetes/apps/observability/vmalert` runs one vmalert (chart `victoria-metrics-alert`, no
operator) that evaluates LogsQL rules against [VictoriaLogs](victoria-logs.md) and sends firing
alerts to the Alertmanager from `kube-prometheus-stack`. It is the alerting path for apps that log
their work but export no metrics, the absence-of-success pattern that AGENTS.md asks for.

## Adding a rule

Rules live in the HelmRelease under `server.config.alerts.groups`. A group needs `type: vlogs`.

- **Stream filter, not pod name.** Match `{kubernetes.pod_namespace="...",kubernetes.pod_name=~"app-server-.+"}`;
  the pod name changes on every rollout.
- **Absence needs `stats`.** A query with no match returns no rows, so no alert. `| stats count() as c | filter c:0`
  returns one row with `c=0` when the window is empty.
- **Labels.** Set `severity` and `namespace` so the existing Alertmanager routes apply (`warning` pushes once, then daily).
- **No unit test.** `vmalert-tool unittest` replays PromQL series and cannot evaluate LogsQL, so check a new
  rule against a window where the failure really happened:

  ```bash
  kubectl get --raw "/api/v1/namespaces/observability/services/victoria-logs-server:9428/proxy/select/logsql/query?query=<urlencoded>"
  ```

## Checking it

```bash
kubectl get --raw "/api/v1/namespaces/observability/services/vmalert-server:8880/proxy/api/v1/rules"
```

Each rule reports `state`, `lastError` and `lastEvaluation`; an empty `lastError` means the query ran.

## Recording rules

A `type: vlogs` group can also hold `record:` rules. vmalert writes their results to Prometheus through
`server.remoteWrite` (Prometheus runs with `enableRemoteWriteReceiver: true`), so Grafana can chart
data that exists only as log lines. Each rule's query must contain a `stats` pipe, which `math`,
`filter` and `fields` may follow. A stats result becomes the value, and the `by (...)` fields become
the labels.

- **Counts per window.** A rule with no `_time:` filter gets vmalert's own `_time:<interval>`, evaluated
  on aligned windows, so each record is counted once. `sum_over_time(<rule>[1d])` is then that day's
  total. These rules are suffixed `:5m`.
- **Current values.** A rule with its own `_time:` filter, such as an age over 28 days, is a gauge.
  vmalert cannot backfill it.
- **Timestamps.** vmalert stamps a sample with its evaluation time, less the 30s evaluation delay,
  rounded down to the interval. A group that evaluates within 30s of the boundary therefore stamps
  the previous boundary. On 2026-12-03 the `loops-metrics` group evaluated at :26 past, so the 09:20:26
  run recorded 09:15:00. A sample that lands more than 5m old falls outside Prometheus's instant-query
  lookback, so read a gauge as `last_over_time(<rule>[15m])`.
- **Retention.** Prometheus keeps 14 days. The records stay longer in VictoriaLogs.

### loops-metrics

These rules are built from the scheduled agent runs' records (`{app="loops"}`), one start and one
finish per run. They feed the **Loops** dashboard (`app/dashboards/loops.json`):

| Series | Labels | Meaning |
| --- | --- | --- |
| `loops:starts:5m` | `loop` | Runs started |
| `loops:finishes:5m` | `loop`, `outcome` | Runs finished, by outcome |
| `loops:needs_human:5m` | `loop` | Finishes that set `needs_human` |
| `loops:missed:5m` | `loop` | Runs due by the loop's schedule that never started (written by `loops-missed`) |
| `loops:duration_seconds_sum:5m`, `loops:duration_seconds_max:5m` | `loop` | Run time as the run measured it (`duration_s`) |
| `loops:last_success_age_seconds` | `loop` | Seconds since the last `changed` or `nothing` finish; retired loops drop out |
| `loops:max_age_seconds` | `loop` | The allowance from the newest start record (24h when unset), as LoopStale uses it |
| `loops:unfinished_runs:1d` | `loop` | Starts in the last day with no finish after an hour |

A run that the cloud permission check refuses, or that never fires, writes no record of its own. The
`loops-missed` CronJob (every 15 minutes) reads each loop's schedule from its prompt in the private
loops repository and writes an `event: missed` record, with the run's `due` time, for every due time
in the last day with no start within 50 minutes; `LoopMissedRun` alerts on each one. Retired loops and
loops with no start in 28 days (LoopStale's case) are skipped, and so are due times before the prompt's
last commit: a changed schedule does not count against the hours before it.
