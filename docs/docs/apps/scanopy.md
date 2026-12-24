# Scanopy

Network-documentation app in the `network` namespace. Auto-generates
L2/L3/workload/application diagrams by continuously scanning the infrastructure.

## Purpose

- The server runs the Rust API and bundled Svelte UI on port `60072`.
- The daemon handles SNMP, LLDP and ARP discovery and listens on port `60073`.
- The server stores the inventory in the shared CNPG cluster.
- Each HelmRelease (`scanopy` and `scanopy-daemon`) declares its own inline `app-template` source.
- Internal-only app: exposed on `envoy-internal` at `scanopy.${SECRET_DOMAIN}`.

## Design decisions

- **Daemon networking uses a single `hostNetwork` replica.** One scanner total
  for the flat LAN /24; a per-node DaemonSet was rejected because all nodes share the same /24
  and would scan it three times, and two hostNetwork pods would contend for host port `60073`
  during a rollout. `SCANOPY_NAME: scanopy-codelooks` is a fixed static identity (previously
  derived from `spec.nodeName` when the daemon was a DaemonSet). `SCANOPY_INTERFACES=enp1s0np0`
  restricts L2 scanning to the physical LAN NIC, preventing the hostNetwork daemon from
  auto-scanning Cilium pod/service CIDRs and saturating node conntrack. This only limits L2
  scanning, though: Scanopy still L3-scans remote subnets it discovers via SNMP routing tables, so
  its conntrack footprint grows as more routable subnets appear on the network.
  The daemon uses `dnsPolicy: ClusterFirstWithHostNet`. Multus was rejected: the only existing NAD is a macvlan
  on the same primary NIC, so it adds nothing over hostNetwork without authoring VLAN-tagged NADs.
- **Database: shared CNPG `postgres18-rw.database.svc`.** Cluster standard (metabase, netbox). A
  declarative CNPG tenant (`database/cloudnative-pg/tenants/scanopy.yaml`) provisions the DB +
  role; the Flux Kustomization `dependsOn` `cloudnative-pg-tenants` in `database`.
- **DB TLS: `?sslmode=require`.** CNPG presents a valid cert-manager cert (`postgres18-tls`, real
  SANs + issuer DN), so the chain verifies. Matches NetBox. The `sslmode=disable` used by Metabase
  is a JVM-only workaround (Java's strict TLS verifier) and does not apply to Scanopy's Rust client.
  Hardening path is `verify-full` with a mounted `ca.crt` + `sslrootcert`; never drop to `disable`.
- **Auth: built-in password login.** No OIDC/SSO in v1; first run creates the admin in the UI.
- **SMTP: smtp2graph at `smtp.${SECRET_DOMAIN}:25` with STARTTLS and a login.** Scanopy's mailer
  (lettre) uses implicit TLS on 465 and requires STARTTLS on any other port, always sends AUTH,
  and enables email only when relay, username, password and from address are all set. So it
  connects by the name on smtp2graph's Let's Encrypt certificate, and logs in as user `scanopy`
  (password `SCANOPY_SMTP_PASSWORD` in the `scanopy` 1Password item, which the smtp2graph
  ExternalSecret also reads). See [smtp2graph](smtp2graph.md#tls-starttls-offered-not-required):
  Scanopy can send only while the relay offers STARTTLS (step 2 there, live since 2026-10-14).
  Until 2026-10-14 email was silently off, because only the relay and from address were set.
- **SNMP credentials.** The ExternalSecret selects two read-only communities from the
  monitoring item. Scanopy needs a separate credential and assignment in its database
  for each file. See [SNMP and inferred hosts](#snmp-and-inferred-hosts).
- **Docker-socket scan source dropped.** Talos runs containerd with no Docker socket, so it is
  disabled explicitly with `SCANOPY_ENABLE_LOCAL_DOCKER_SOCKET=false`.
- **Components**: `volsync` (`VOLSYNC_CAPACITY: 5Gi`) backing the server `/data` PVC. (Gatus
  monitoring is automatic via the gatus-sidecar chart, which auto-discovers the HTTPRoute; the old
  `gatus/guarded` DNS-check component is gone.) The optional metrics endpoint is disabled.

## Weekly discovery

The scheduled Unified discovery runs at 00:00 UTC on Sunday. Four consecutive runs from
22 November through 13 December 2026 stopped after the daemon restarted. Kubernetes recorded
an OOM kill at the 512 MiB limit on 13 December. The daemon logged `deep_scan_concurrency=4032`
on all four runs. This was the worker limit, not a count of hosts scanned.

Scanopy v0.20.5 ignores `SCANOPY_CONCURRENT_SCANS`. Its
[Linux worker calculation](https://github.com/scanopy/scanopy/blob/v0.20.5/backend/src/daemon/utils/base.rs#L727-L768)
uses the process open-file limit. With the current 200-port batch, one ARP subnet and a limit
of 1,536, it allows `floor((1536 - 203 - 2) / (200 + 50 + 10)) = 5` workers. The launcher sets
both limits because the daemon raises its soft limit at startup if the hard limit permits it.
A `DeepScanConcurrencyReduced` warning is expected. Check `deep_scan_concurrency` again after
changing the batch size or upgrading.

On 18 December the five-worker incremental run still hit the 1 GiB limit. With a temporary
4 GiB limit the retry rose from about 410 MiB to 2.26 GiB in seconds, then the watchdog
stopped it with `SessionStoppedResponding`. The job logged `Deep scan complete` for one host
without a corresponding `Processed host`. The [patched daemon](#temporary-daemon-image)
processed that host and completed the incremental run within 1 GiB.
[H-26](../operations/hardening-backlog.md#h-26-scanopy-can-report-success-while-weekly-discovery-fails-resolved-2026-12-18)
records the recovery checks.

Check the container's cgroup `memory.peak` during a run. Scrapes can miss the burst.

One possible cause is a large response. The v0.20.5
[reader](https://github.com/scanopy/scanopy/blob/v0.20.5/backend/src/daemon/utils/scanner.rs#L27-L43)
sets a deadline without a byte limit. The
[matcher](https://github.com/scanopy/scanopy/blob/v0.20.5/backend/src/server/services/impl/patterns.rs#L1144-L1162)
searches the body even when the endpoint or status already ruled out a match.

Keep `scan_rate_pps: 100` in the discovery's Speed settings. A recreated discovery defaults
to 500 per host. The first full scan after the October repair saturated conntrack for 15 minutes.
See [KB-023](../troubleshooting/kb/023-node-conntrack-saturation-host-network-scanner.md).

Check the latest Unified run in Scans for `Complete` and confirm that physical links were
updated. [vmalert](vmalert.md) raises `ScanopyDiscoveryStale` after eight days without a
successful Unified session. It matches the daemon's start and finish by session ID. Interface
refreshes run on startup and also report success, even when every weekly scan fails.

### Temporary daemon image

The [build workflow](https://github.com/LukeEvansTech/talos-cluster/blob/main/.github/workflows/scanopy-daemon.yml)
tests the patch on pull requests. After merge it publishes a commit-tagged image to GHCR.
The patch retains the first 128 KiB of each HTTP response and skips the body search if the
endpoint or status does not match. A service marker beyond that prefix can be missed.
The patched source and build recipe are in `/usr/share/doc/scanopy/scanopy-source.tar.gz`.

The server still uses its upstream image. Renovate leaves Scanopy image updates for manual
review so the server, runtime base and pinned source can be checked together.
To retire the patch, confirm the upstream release bounds reads and avoids unnecessary body
searches. Restore the upstream daemon by digest and check its user, writable config path and
socket permissions together. After a successful Unified run, remove the temporary build workflow,
`.github/scanopy-daemon/` and the Scanopy rule in `.renovaterc.json5`. Reverting the
deployment restores the old daemon with the known discovery failure.

## SNMP and inferred hosts

Check the existing monitoring inventory for the exact device and address before assigning
a credential. In **Inventory → Credentials**, use an SNMP community with daemon OS `Unix`
and file path `/run/secrets/scanopy-snmp/profile-a` or `/run/secrets/scanopy-snmp/profile-b`.
Match the property in `externalsecret-snmp.yaml` to the monitoring profile. The Secret is
mounted as a directory so the next read picks up rotations after Kubernetes updates the mount.

Restrict each assignment to verified addresses. Leave the site list empty. A site assignment
tries the community on every host. Check for fresh SNMP data after discovery because an
assignment alone can clear the missing-credential issue even if authentication failed.

### Address scope after discovery

In v0.20.5 the daemon reports a working SNMP credential against the whole host. The server
then widens the assignment to every non-loopback address on that host. The local PostgreSQL
trigger `scanopy_pin_snmp_address` on `public.host_credentials` pins the two read-only profiles
to the four verified addresses on insert and update. It rejects an unknown host or a stale
address on those writes. Deleting an assignment still works.

The trigger and its address list live in the Scanopy database, outside Flux. Review them
before changing an address, recreating a credential or upgrading the app. A fresh database
needs the guard before discovery uses these profiles. Check that each assignment still has
one matching address after a successful run and that neither profile has a site assignment.
Once the server preserves address scope on its own, drop the trigger first and then its
function, `public.scanopy_pin_snmp_address()`.

### Inferred hosts

In **Review unconfirmed hosts**, check the reporting interface and the age of its forwarding
table. On 18 December all 79 records had only a MAC address from tables last updated in June
or July. An inference date in November did not indicate a fresh sighting. Confirm only records
with independent evidence. Dismissal preserves the record. Deleting it allows the next
scan to infer it again.

In v0.20.5 a direct observation can change the source to `Discovery` while the host stays
hidden. After discovery, check for [H-27](../operations/hardening-backlog.md#h-27-scanopy-can-hide-a-rediscovered-host)
with this read-only query in the Scanopy database. Expect zero.

```sql
SELECT count(*) AS hidden_after_discovery
FROM hosts
WHERE valid_to IS NULL AND snapshot_id IS NULL
  AND dismissed_at IS NOT NULL AND source->>'type' = 'Discovery'
  AND last_seen_at > dismissed_at;
```

For each match, verify the original MAC, a fresh direct observation and any conflicting
address claims before restoring visibility. A refreshed forwarding table alone is insufficient.

## Deploy gotchas

- **Keep the daemon and proxy settings together.** The daemon reads only its key and site ID
  from `scanopy-secret` and polls `https://scanopy.${SECRET_DOMAIN}` through Envoy. With
  `SCANOPY_CLIENT_IP_SOURCE=RightmostXForwardedFor`, requests to the API without that header
  return HTTP 500. A direct Service URL broke check-ins in #8158. The app's Cilium policy
  blocks direct requests from other same-namespace and observability pods that could supply
  their own header. The kubelet's health endpoints are outside the API middleware.
  After a rollout, verify that the last check-in advances. To revert, unset the server's
  [client IP source](https://scanopy.net/docs/reference/server-configuration/#reverse-proxy)
  before switching the daemon back to the Service.
- **ExternalSecret key coverage.** `scanopy-secret` must carry `SCANOPY_DATABASE_URL`,
  `SCANOPY_DAEMON_API_KEY`, `SCANOPY_NETWORK_ID` and `SCANOPY_SMTP_PASSWORD`.
  Check that `scanopy-snmp-secret` has only `profile-a` and `profile-b` and that both
  files are nonempty in the daemon. Render-time CI cannot verify the remote fields.
- **Secrets must live in the `Talos` 1Password vault** (the ClusterSecretStore only reads `Talos`).
  Create the `scanopy` item via the `op` CLI. `SCANOPY_NETWORK_ID` is a lowercase UUID.
  Rotate the SNMP communities in the shared `snmp-exporter` item.
- **`volsync` component lives in `ks.yaml` `spec.components` only**, not also in
  `app/kustomization.yaml`, or it double-applies. The PVC it creates is named `${APP}` (`scanopy`),
  referenced by the server's `persistence.data.existingClaim`.
- **hostNetwork port `60073`** is bound on every node's host IP. Confirm nothing else uses it.
- **Daemon config is an `emptyDir`; the daemon's identity lives on the server.** Since v0.18.0 a
  daemon key that is not bound to a daemon (`api_keys.daemon_id` NULL, as every key from before
  v0.18 is) takes the daemon's identity only from the `X-Daemon-ID` header. A config without an id
  is rejected: `403 Daemon context required`, retried six times, then the pod sits Running and
  healthy and does nothing. The config used to live on a per-node hostPath
  (`/var/lib/scanopy-daemon`), so each node had a different saved id, and the daemon re-registered
  as a new daemon whenever it changed node (16 daemon records by October 2026). It had not
  checked in since 2026-07-26: DNS/network failures first, then the 403. Fixed on 2026-10-14 by
  binding the key in `SCANOPY_DAEMON_API_KEY` to daemon `scanopy-codelooks` in the database
  (`update api_keys set daemon_id = <daemon id> where id = <key id>`) and moving the config to
  `emptyDir`. A fresh config now resolves to that daemon from the key alone. **If the key is ever
  regenerated or the database restored to before 2026-10-14, re-bind it**, or create a new daemon
  in the UI, which issues a key that is already bound. The old hostPath directories on the nodes
  are now unused.
- **The patched daemon runs as UID 65532.** It writes to `/home/scanopy/.config/daemon`
  and logs to the container stream. The executable acquires `NET_RAW` for ARP and ICMP
  after the shell sets the open-file limit. With `no_new_privs` the health endpoint still
  answered but the daemon lost that capability in testing. Check `CapEff` after rollout.
- **Both images are pinned by digest.** The temporary daemon image needs a matching build
  from the pinned source whenever the upstream version changes.
- **Server strategy is `Recreate`, not `RollingUpdate`.** The single replica mounts an RWO
  ceph-block PVC, so a surge pod scheduled on another node during a rolling update would deadlock
  on multi-attach; Recreate tears the old pod down first. If the old pod sticks in `Terminating`,
  Helm's 5-minute timeout can thrash between upgrade and rollback: recover by suspending the
  HelmRelease, force-deleting the pod, then resuming (`cleanupOnFail` and `remediation.retries`
  bound the blast radius).

## Operational notes

- Check Kustomization + both HelmReleases reach `Ready=True`:

  ```bash
  flux -n network get kustomization scanopy
  flux -n network get helmrelease scanopy scanopy-daemon
  ```

- Verify both ExternalSecrets are `SecretSynced=True` and their target Secrets exist:

  ```bash
  kubectl -n network get externalsecret scanopy scanopy-snmp
  kubectl -n network get secret scanopy-secret scanopy-snmp-secret
  ```

- Confirm DB provisioning + TLS connect from the server pod:

  ```bash
  kubectl -n database get databaserole,database scanopy
  kubectl -n network logs deploy/scanopy -c app | grep -iE 'tls|ssl|database|connect'
  ```

- Check the daemon's limits and verify its latest check-in in Scanopy:

  ```bash
  kubectl -n network exec deploy/scanopy-daemon -- grep -E '^(Uid|CapEff):' /proc/1/status
  kubectl -n network exec deploy/scanopy-daemon -- grep 'open files' /proc/1/limits
  kubectl -n network logs deploy/scanopy-daemon | grep -oE 'deep_scan_concurrency=[0-9]+'
  ```

- The server container runs with no restrictive `securityContext` (writes `/data`, reads
  `/app/static`); harden to `runAsNonRoot`/`readOnlyRootFilesystem` only after confirming it stays up.
- **Watch daemon conntrack usage as the network grows.** The daemon's L3 SNMP-discovered scanning
  is not limited by `SCANOPY_INTERFACES` (see Design decisions), so node conntrack usage grows as
  more subnets become routable. The validated peak was about 9% of the default `nf_conntrack_max`
  (262144) before that growth. If usage nears the limit, raise `net.netfilter.nf_conntrack_max` via
  the `SysctlConfig` in `talos/cluster.yaml.j2`, or narrow the scan scope per-discovery in the Scanopy
  UI.
- Follow-ups out of scope for v1: OIDC/SSO and Prometheus metrics.
