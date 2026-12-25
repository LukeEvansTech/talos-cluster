# VictoriaLogs

## Purpose

`kubernetes/apps/observability/victoria-logs` runs the single-node VictoriaLogs server (`app/`)
and its log collector DaemonSet (`collector/`), which ships Kubernetes pod logs into it.

## Native syslog listener

The server's syslog listener is a local sink for senders that don't fit the sentinel-syslog
pipeline. Some hosts ship logs directly here to close a compliance finding that flagged them with
no remote log target at all, and stay on this local pipeline by decision rather than being routed
through the shared relay. Any other sender that wants a full local copy alongside that relay can
use the same listener.

- It listens on both TCP and UDP, but senders should prefer TCP. Syslog over UDP truncates at 480
  bytes, and both current senders can lose the tail of a longer message that way.
- `syslog.timezone: "UTC"` is set explicitly because RFC3164 timestamps carry no timezone field,
  and both current senders already keep their clocks in UTC.
- The listener binds `:5514`, not `:514`, because the pod runs non-root. The LoadBalancer Service
  in `extraObjects` remaps the LAN-facing `514` to the pod's `5514`.

### Senders that go quiet

`SyslogSenderQuiet` (in the vmalert HelmRelease) fires when an address that logged in at least 12
separate hours of the last 7 days has sent nothing for 24 hours. It also clears once fewer than 12
active hours are left in that window: up to a week for a busy sender, sooner for a sparse one. So a
device retired on purpose needs no rule change, but a resolved alert does not prove the sender is back.

- **Grouped by `remote_ip`, not `hostname`.** Some devices send RFC3164 lines with no hostname, and
  the parser then takes the first word of the message instead (`last message repeated 2 times`
  becomes the host `last`). `syslog.useRemoteIP` records the real address, which the LoadBalancer
  preserves because Cilium runs in DSR mode. The alert shows the hostname that address logged most
  lines under.
- **24 hours, not the 3 hours this was adapted from.** The switches log only on events. Over the 28
  days to 2026-12-15 the quietest went 18 hours between lines. Backtested every 6 hours from
  2026-11-24, grouped by hostname because older lines have no `remote_ip`, a 3-hour window fired on
  both switches throughout; 24 hours fired only for the one real outage.

## Sign-in

The host is behind a Pocket ID sign-in at the gateway (`app/securitypolicy.yaml`,
[how that works](pocket-id.md)). Three kinds of caller pass it:

- **A person** signs in with a passkey (tier `infra`).
- **A program that reads** sends a token for the Pocket ID client `agent-monitoring`, which may only
  `GET` or `POST` under `/select/`. The scheduled loops outside the cluster do this.
- **A program that writes** needs nothing. `app/httproute.yaml` keeps `/insert/elasticsearch` and
  `/insert/jsonline` on a route of their own with no policy, because Vector and Home Assistant
  cannot sign in. Anything that can reach the internal gateway can therefore still add log lines, but not read them.
  A sender that uses another write path needs that path added there.

Pods that the namespace's network policy admits talk to the Service directly and skip the sign-in, and so does
the tailnet Service below. `kubernetes/apps/observability/netpol.yaml` lists those pods. The `ukwatch` and
`autotrader` jobs only write, so their rules admit only `POST /insert/jsonline` (a Cilium L7 rule, which
answers any other request with a 403). A job that changes its write path needs the new one added there.

## Tailnet access for the seedbox collector

`extraObjects` adds a second Service (`victoria-logs-tailnet`) alongside the chart's own server
Service, exposed under the tailnet hostname `victoria-logs`. The seedbox's Vector collector uses it
to push its Docker and journald logs over Tailscale (#3385). The chart's Service is headless
(`clusterIP: None`, the StatefulSet default), and the tailscale-operator refuses to publish a
headless Service ("headless Services are not supported").

The second Service is an `ExternalName` pointing at the headless Service's DNS name, not a
`ClusterIP`. For a `ClusterIP` Service the operator's proxy DNATs tailnet packets to the
ClusterIP inside its own pod network namespace. Cilium runs socket LB with full coverage
(`socketLB.hostNamespaceOnly` unset, #3755), which turns off per-packet service translation in the
pod datapath, so those SYNs left the node still addressed to the ClusterIP and timed out. For an
`ExternalName` Service the proxy resolves the name itself and DNATs straight to the pod IP, which
needs no service translation. The proxy re-resolves every 10 minutes, so after the server pod is
rescheduled the seedbox's pushes fail for up to that long and Vector retries them.

`allow-tailnet-proxy-to-victoria-logs` in `kubernetes/apps/observability/netpol.yaml` admits the proxy
pod by the name and namespace of this Service, so a rename needs the same change there.

## Collector volume mount propagation

The collector DaemonSet overrides the chart's `defaultVolumeMounts` to add
`mountPropagation: HostToContainer` on the `/var/lib` mount (#3729). The chart's default _private_
propagation snapshots the host's mount tree at pod start: any CSI staging mount that happens to be
live at that moment stays pinned inside the collector's mount namespace forever, since kubelet's
later `NodeUnstageVolume` cannot propagate into a private mount. The RBD image stays mapped and
the PVC can never attach on another node, stalling with `rbd image ... is still being used`.
`HostToContainer` lets those unmounts reach the collector's mount namespace instead.

## Networking

`victoria-logs-syslog`'s LoadBalancer uses `externalTrafficPolicy: Cluster`, not `Local`, for the
same reason `wazuh-syslog` does (see [wazuh's docs](wazuh.md#networking)): Cilium's L2 lease
election can hand the address to a node without the serving pod, which then drops the traffic
under `Local`. Days of lost logs on sentinel-syslog first surfaced this
([#4070](https://github.com/LukeEvansTech/talos-cluster/pull/4070)).

The syslog Service's `targetPort`s (`syslog-tcp`, `syslog-udp`) name the chart's own container
ports instead of a hardcoded number. Setting the `syslog.listenAddr` args on the server makes the
chart declare its ports under those same names, so a future listener port change needs no matching
edit on the Service.
