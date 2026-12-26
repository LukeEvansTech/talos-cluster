# VictoriaMetrics

## Purpose

VictoriaMetrics is the candidate replacement for Prometheus. Prometheus still scrapes, evaluates
rules and sends every notification, and copies all its samples to the `victoriametrics` store.

## The trial

A scraper (`vmagent`) and a rule evaluator (`vmalert`) run beside Prometheus and read the same
monitors and rules, which the operator converts from the Prometheus objects. They differ from the
live system in three ways:

- They write to a separate store, `trial`, so a gap in their scraping shows up as a gap instead of
  being hidden by the samples Prometheus sends to the main store.
- `notifier.blackhole` is set, so `vmalert` evaluates and records alerts and sends none.
- `vmagent` skips the slow devices, APIs and remote links listed in its relabel templates, where a
  second scraper could make the live scrape time out. Alerts on those jobs cannot be compared
  during the trial.

Metrics that jobs push to Prometheus, such as the recording rules from the log-based
[vmalert](vmalert.md), are not in the trial store either.

The trial started on 2026-12-24. Its 50 GiB volume holds about three weeks of samples, so decide
before mid-January 2027.

## Comparing the two

```sh
just kube metrics-parity observability/kube-prometheus-stack-prometheus:9090 observability/vmsingle-trial:8428
just kube alert-parity observability/kube-prometheus-stack-prometheus:9090 observability/vmalert-victoriametrics:8080
```

Expect the differences that come from the skipped jobs and pushed metrics. The main store's own
metrics also appear twice, because both a ServiceMonitor and the operator's scrape select it.

A rule over a one-minute window on a target scraped every 60 seconds never evaluates in Prometheus,
which needs two samples inside the window. VictoriaMetrics also uses the sample before the window,
so such a rule starts working there.

## Ending the trial

Remove the `trial` store from `extraObjects` either way; its volume goes with it.

**To keep Prometheus**, disable `vmagent` and `vmalert` and set `disable_prometheus_converter: true`.
That setting stops new conversions but leaves about 290 converted objects behind, because each is
deleted only with the monitor or rule it came from. Delete the operator objects whose owner
reference has an `apiVersion` of `monitoring.coreos.com`.

**To replace Prometheus**, make these changes together:

- remove the `remoteWrite`, `datasource` and `remoteRead` overrides, so both use the main store
- remove Prometheus's `remoteWrite`, or the main store gets every sample twice
- remove the `drop` rule from the relabel templates, so the skipped jobs are scraped; keep the one that
  puts `namespace` on the probes, which the operator does not carry over
- replace `notifier.blackhole` with a notifier, or no alert is ever sent
- settle the alert tests that differ under `vmalert-tool` first
  ([hardening backlog](../operations/hardening-backlog.md) H-30)
