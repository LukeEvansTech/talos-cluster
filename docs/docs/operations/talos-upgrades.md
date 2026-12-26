# Talos upgrades

How tuppr upgrades Talos on this cluster, what tends to block it, and what changed when the fleet
moved to 1.14 and 1.15.

## Health checks

tuppr runs these checks before it touches each node. If one fails, the plan stalls until the
condition clears.

```yaml
healthChecks:
  - apiVersion: volsync.backube/v1alpha1
    expr: status.conditions.filter(c, c.type == "Synchronizing").all(c, c.status == "False")
    kind: ReplicationSource
  - apiVersion: ceph.rook.io/v1
    expr: status.ceph.health in ['HEALTH_OK']
    kind: CephCluster
```

### VolSync ReplicationSource

Every ReplicationSource must report `Synchronizing=False`, so no backup is mid-run when a node
reboots. To list the ones still syncing:

```bash
kubectl get replicationsource -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}: Synchronizing={.status.conditions[?(@.type=="Synchronizing")].status}{"\n"}{end}' | grep -v "False"
```

Wait for them to finish, or look for a stuck job (see below).

### CephCluster health

The CephCluster must report `HEALTH_OK`.

```bash
# Current health
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph health

# Full status
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph status
```

## Common blockers

### Ceph HEALTH_WARN from mgr crash reports

The plan stalls with Ceph reporting `HEALTH_WARN` because of crash reports nobody has archived:

```text
health: HEALTH_WARN
        9 mgr modules have recently crashed
```

The mgr crashed at some point and recovered on its own, but Ceph keeps the warning until the
reports are archived:

```bash
# List crash reports
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph crash ls

# Archive them all to clear the warning
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph crash archive-all

# Confirm health is back to OK
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph health
```

### Other Ceph warnings

| Warning                   | Cause                         | Resolution                                                            |
| ------------------------- | ----------------------------- | --------------------------------------------------------------------- |
| `clock skew detected`     | NTP sync issues between nodes | Fix time synchronization                                              |
| `osds are down`           | OSD pods not running          | Check OSD pod status and logs                                         |
| `pgs degraded`            | Data not fully replicated     | Wait for rebalancing or investigate failed OSDs                       |
| `pool has no application` | Pool misconfiguration         | Set pool application: `ceph osd pool application enable <pool> <app>` |

```bash
kubectl -n rook-ceph exec deploy/rook-ceph-tools -- ceph health detail
```

### A ReplicationSource stuck synchronizing

If a ReplicationSource stays at `Synchronizing=True`:

```bash
# Find it
kubectl get replicationsource -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}: Synchronizing={.status.conditions[?(@.type=="Synchronizing")].status}{"\n"}{end}' | grep "True"

# Read its status
kubectl describe replicationsource <name> -n <namespace>

# Find the job or pod behind it
kubectl get pods -n <namespace> | grep <replicationsource-name>
```

### Image verification failures

An upgrade (or any pull of a Sidero image) fails with:

```text
image verification failed: no valid signature found
```

Every node cosign-verifies `ghcr.io/siderolabs/*` and `factory.talos.dev/*` images at pull time.
See [image verification](../architecture/image-verification.md) for the rules and identities.
Upgrades pull the factory installer image through this check, so a verification failure blocks the
upgrade before anything is written to disk.

Work through it in this order:

1. Verify the exact image by hand and compare the signing identity against the rule:

   ```bash
   mise exec "aqua:sigstore/cosign@latest" -- cosign verify \
     --certificate-oidc-issuer=https://accounts.google.com \
     --certificate-identity=image-factory-signing@talos-production.iam.gserviceaccount.com \
     "factory.talos.dev/installer-secureboot/<schematic>:<version>"
   ```

2. If cosign fails too, Sidero has probably rotated its signing identity or changed the signature
   format. Check recent `siderolabs/talos` and `siderolabs/image-factory` releases, update the
   identities in the `ImageVerificationConfig` of `talos/cluster.yaml.j2` and re-apply.
3. If cosign succeeds but the node still rejects the image, suspect the Talos-side verifier. The
   OCI-referrers format bug (siderolabs/talos#13639) is the known class of failure.

To bypass the check in an emergency, remove the `ImageVerificationConfig` document from
`talos/cluster.yaml.j2`, apply to the affected node (no reboot), and restore it after the upgrade.

## Kubernetes patch versions

A Kubernetes **patch** bump (a Renovate `ghcr.io/siderolabs/kubelet` PR moving `talenv.yaml`
and the tuppr `KubernetesUpgrade` together) is supported on the current Talos
release. The `Images` list in Talos release notes is only the default it installs, not a ceiling:
Talos supports Kubernetes per **minor** (Talos 1.15: 1.33 to 1.38). v1.37.1 ran on Talos v1.14.1
from 2026-09-29, through tuppr in about 7 minutes with no drain or reboot. Only a **minor** bump
needs a Talos release whose support matrix lists it.

## Watching an upgrade

```bash
# Upgrade pods
kubectl get pods -n system-upgrade -w

# tuppr upgrade jobs
kubectl get jobs -n system-upgrade

# tuppr controller logs
kubectl logs -n system-upgrade -l app.kubernetes.io/name=tuppr -f

# Node versions
kubectl get nodes -o custom-columns=NAME:.metadata.name,VERSION:.status.nodeInfo.kubeletVersion,OS:.status.nodeInfo.osImage
```

## Bypassing a blocked upgrade

tuppr's `TalosUpgrade` spec has no `force` field. Either clear the blocking condition (archive the
Ceph crash reports, wait for VolSync to finish, fix whatever the health check is reporting) or
upgrade the node out of band with `talosctl`, which skips tuppr entirely.

For the manual route, prefer the existing `just talos upgrade-node <node>` recipe in
`talos/mod.just`. It reads the installer image and version from `talenv.yaml`, so you do not have to
assemble the flags yourself. The command it wraps is:

```bash
talosctl upgrade --nodes <node-ip> --image <talos-installer-image>:<version> --timeout=10m
```

Replace `<node-ip>` and `<version>` with the target node address and the Talos version from
`talos/talenv.yaml`.

`talosctl upgrade` exits 0 even when the bootloader reverts to the old version. The recipe reads the
node's `osImage` back for up to five minutes and fails if it is not the requested version; after the
raw command, check it yourself with the node versions command above.

Only do this when you know why the check is failing. The check exists to stop a reboot from making
that problem worse.

## Rolling reboot procedure

For a planned reboot of every node outside tuppr (a machine-config change that needs a reboot, a
firmware or BIOS change, re-staging every Ceph volume), this is the sequence that ran cleanly on
all three nodes three times in September 2026: Ceph re-converged in under 90 seconds each, no boot
stall and no bootloader revert. It is scripted; the sections below say why each step exists.

```bash
just talos roll-guards up                  # noout + the tuppr CR's silences
just talos roll-node <node> check          # non-disruptive: Ceph, etcd, miroir loop count
just talos roll-node <node>                # one node, 8-13 min; last line ROLL-DONE or ROLL-FAIL
just talos roll-guards down                # unset noout, expire silences, restore the CNPG PDB
```

Run one node at a time, each only after the previous printed `ROLL-DONE`.

### Guards, before the first node

- **Ceph**: `ceph osd set noout` in the toolbox, so the two OSDs on the rebooting node are not
  rebalanced away. **Unset it at the end** (`ceph osd unset noout`).
- **CNPG**: the `postgres18-primary` PodDisruptionBudget allows 0 disruptions by design, and the
  drain blocks on it. Patch `spec.enablePDB: false` on the `Cluster` (`kubectl -n database patch
  cluster postgres18 --type merge -p '{"spec":{"enablePDB":false}}'`) **immediately before each
  node's drain**, not once at the start: the Kustomization reconciles hourly and restores the
  field, and a roll that started late in that hour finds the PDB back at 0 allowed disruptions on
  the second node. Alternatively suspend the `cloudnative-pg-cluster` Kustomization for the window
  and resume it explicitly afterwards. Setting only `nodeMaintenanceWindow` does **not** relax
  it. The primary fails over cleanly on eviction. **After the last node**, do not leave the
  primary unprotected for up to an hour: `flux reconcile kustomization cloudnative-pg-cluster -n
  database` restores `enablePDB` immediately (or `flux resume` if you suspended it), and
  `kubectl -n database get pdb` should show the primary PDB back at 0 allowed disruptions.
- **Alertmanager**: silences copied **exactly** from the two `silences` matchers in the tuppr
  `TalosUpgrade` CR (`kubernetes/apps/system-upgrade/tuppr/upgrades/talosupgrade.yaml`), for about
  three hours: the `CephMonDown|CephOSDDown|…` list and the `KubeNodeUnreachable|…|TargetDown`
  list. Do **not** widen them to `Ceph.*`: `CephMonDownQuorumAtRisk`, `CephHealthError`, the etcd
  member alerts and `MiroirVolumeQuorumLost` are deliberately left audible so a second failure
  during a reboot still pages. Create them through a port-forward to the Alertmanager service and
  `POST /api/v2/silences`; `kubectl create --raw` is rejected. Expire them by ID when done.

### Per node

1. `kubectl cordon <node>`, then
   `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --force` (45 to 100 seconds).
2. Pin the miroir agent off the node, exactly as in the
   [upgrade revert procedure](#upgrade-didnt-take-node-reboots-into-the-old-version) (a
   `nodeAffinity` patch on the DaemonSet), and wait for its pod to go. Otherwise it re-attaches the
   loop devices within about 30 seconds of the detach.
3. Detach the miroir loop devices and confirm the count stays at zero for two 15-second polls.
   Three ways this step silently does nothing: `kubectl debug node/<node>` returns **before** the
   pod finishes, so poll for the pod, wait for `Succeeded`, read its log, then delete it; the
   `backing_file` in sysfs is rendered relative to the creating process's mount namespace, so a
   filter on `/var/...` matches nothing from the debug container (match `*.img` instead); and only
   the `.img` loops matter, `loop0` to `loop5` are Talos's own squashfs images. Detaching needs no
   `nsenter`: loop devices are global kernel objects, so `losetup -d /host/dev/loopN` from the
   privileged debug container works.
4. `talosctl reboot --nodes <node-ip>`, then verify the version and whatever file or setting the
   reboot was for.
5. Restore the DaemonSet affinity (`null`) and `kubectl uncordon <node>`.
6. Wait for `6/6` OSDs up and every PG `active+clean`, and for all three etcd members healthy,
   before starting the next node.

The leak refills fast: one node was back to about 200 attached loop devices three days after a
detach, so budget for the detach on **every** reboot of that node and never assume a recent one
still holds.

### Run it backgrounded and resumable

`roll-node` takes 8 to 13 minutes. Run it with output redirected to a log and block on the
`ROLL-DONE` / `ROLL-FAIL` line rather than on the command; a tool timeout mid-cycle leaves a node
half-applied. To resume a node that is already cordoned, drained and pinned, pass `skip` as the
phase: it starts at the miroir wait and does not re-run the pre-flight. For a node that already
rebooted but failed afterwards (a transient unpin or uncordon error), pass `finish`: it only waits
for the new boot, unpins, uncordons and re-gates, so it never reboots the node a second time.

### Using it for a version upgrade instead of tuppr

tuppr's `hooks.pre` run once before any node is touched, so it has no slot for the per-node loop
detach. To carry a Talos upgrade through this procedure instead (1.14.0 to 1.14.1 went this way,
3 of 3 first time):

1. `flux suspend kustomization tuppr-upgrades -n system-upgrade` **before** merging the Renovate
   PR, so the `TalosUpgrade` CR keeps the old version and tuppr stays idle.
2. Merge, then `just talos roll-node <node> full upgrade` per node. It installs
   `talenv.yaml`'s `installerImage` at its `talosVersion`, and fails if the node
   comes back on another version (`talosctl upgrade` exits 0 even then).
3. `flux resume kustomization tuppr-upgrades -n system-upgrade`. Every node already matches, so
   tuppr reports `Completed` without acting.

Draining any node can stop `ai/llama-nvidia`, whichever node it runs on. It has the `gpu-preemptible`
priority and requests 6 CPU cores, so a pod evicted from the drained node can preempt it, and it may
stay `Pending` until that node is back. While a trial model (`ai/llama-glimmer`) is deployed it has
the lower `gpu-trial` priority and is evicted first.

The first drain of each node spends four to five minutes retrying the `rook-ceph-osd` eviction
until Rook's own PDB lets it through; that is normal, not a stuck drain.

## Talos 1.15 notes

The kubelet, etcd, CoreDNS, kernel modules, install disk, Talos API access and the Kubernetes and etcd
certificates are separate documents. The `v1alpha1` document keeps what has no document in 1.15: the
machine type, token and CA, the certificate SANs, the Kubernetes bootstrap token, the disk quota
feature, the service log destination and one file on the extra volume.

Talos 1.14 rejects this config, because it lacks the etcd documents and some of the fields. To roll a
node back to 1.14, apply the old config first, then roll back.

Apply a change of this size staged, so nothing restarts until the node is drained:

```bash
just talos apply-node <node> --dry-run
just talos apply-node <node> --mode=staged
just talos roll-node <node>
```

Between the staged apply and the reboot, do not run `talosctl upgrade-k8s`, not even with `--dry-run`.
In 1.15.0 its kube-proxy step applies the running config to every control-plane node for real, which
replaces the staged one. The node then reboots into its old config without an error. After the reboot,
check that the new documents are live:

```bash
talosctl -n <node> get mc v1alpha1 -o jsonpath='{.spec}' | grep -c '^kind:'
```

`KubeServiceAccountConfig` sets `issuerURL` to the cluster endpoint on purpose, although
`KubeAPIServerConfig` overrides the issuer. The URL is also the API audience, and changing that voids
every service account token already mounted in a pod.

`wipe: false` in `UnattendedInstallConfig` does not protect the disk: the installer always wipes it.
Talos skips the install only when it finds an existing META partition.

`KubePrismConfig` sets `readinessCheck: true`, the default in new 1.15 configs. KubePrism then picks API
servers by their `/readyz` answer instead of an open port, so `KubeAuthenticationConfig` must keep
allowing anonymous `/readyz`.

Service and kernel logs go to the `taloslogsrelay` DaemonSet on each node, which forwards them to
VictoriaLogs. It drops `auditd`, which logs every access that permissive SELinux would deny; read those
with `talosctl logs auditd`. `hostDNS.logLevel` is `info` because the default, `debug`, logs every DNS query.

## Talos 1.14 notes

What changed for this cluster when the fleet moved from 1.13 to 1.14 in September 2026, and what
is still pending.

The installer image now comes from the Image Factory. Sidero does not publish
`ghcr.io/siderolabs/installer` for 1.14 or later, so tuppr must be 0.5.3 or newer (it builds the
`installer-secureboot` image from each node's own schematic), and the Renovate pins in
`talenv.yaml` and the `TalosUpgrade` use
`datasource=custom.talos-factory depName=siderolabs/talos` (the home-operations `talosFactory`
preset) instead of the Docker installer tag.

The upgrade is one way. 1.14 ships etcd 3.7 and 1.13 only supports etcd 3.6, so `talosctl rollback`
to 1.13 stops being an option once a node has booted 1.14.

kube-apiserver, controller-manager, scheduler, kube-proxy, cluster network, etcd encryption and
discovery moved to separate documents with 1.14; [the rest followed with 1.15](#talos-115-notes). Keep
each setting in one form only: for most of them Talos rejects a config that has both the document and
the old field.

A config that uses new document kinds only applies to a node that already runs that Talos minor.
Upgrade the nodes first, then dry-run and apply on each node:

```bash
just talos apply-node <node> --dry-run
```

`--mode=reboot` was removed from `apply-config` in 1.14; reboot explicitly if the diff needs it.

1.14 adds `FilesystemTrimConfig` (in `talos/cluster.yaml.j2`), which trims only
the volumes Talos mounts itself. The `kube-system/fstrim` CronJob stays, because it is what trims
the Ceph RBD PVC filesystems and the miroir loop devices. Trimming the LUKS-encrypted `EPHEMERAL`
volume also needs `encryption.allowDiscards: true`, which both `VolumeConfig` documents set.

etcd metrics stay on port 2381 because `listen-metrics-urls` is set. Stock 1.14 moves the HTTP
endpoints to 2383.

### Upgrade "didn't take": node reboots into the old version

tuppr sits in `Rebooting` for about 7 minutes, the node comes back Ready on the old version, tuppr
reports `version mismatch`, `LoaderEntryDefault` points at the old UKI while the new `Talos-vX.efi`
is on the ESP, and `talosctl upgrade --wait` still exits 0. The new version never booted, so do not
debug it as a boot failure.

[KB-028](../troubleshooting/kb/028-talos-upgrade-boots-old-version-loaderentrydefault.md) describes
the same outward symptom with a different recovery (delete `LoaderEntryDefault`, do not re-run the
upgrade). Tell them apart before choosing. This case shows a 5-minute gap between tuppr entering
`Rebooting` (or `talosctl upgrade` printing `installation ... complete`) and the node going down,
and the machined log of that shutdown (stream it with the `KmsgLogConfig` trick below) ends with
`task teardownLifecycle (1/1): failed: context deadline exceeded`, `running emergency volume
cleanup`, and thousands of `error closing luks2-EPHEMERAL: mapped device is still in use` lines. A
prompt reboot with none of that is KB-028. Either recovery leaves the node on the new version; the
loop-device cleanup below is what stops it recurring on the next upgrade.

The cause, read from the 1.13.9 source: the upgrade API installs first, then runs the reboot
sequence. Its `volumeFinalize` / `teardownLifecycle` step has to close the LUKS `EPHEMERAL` volume.
If anything still references `/dev/dm-1` it retries `mapped device is still in use` for 5 minutes,
the sequence errors, and machined's fatal-error handler calls `revertBootloader()`, which puts the
old UKI back as the sd-boot default before rebooting. On this cluster the holder is miroir. Its
loopfile volumes under `/var/mnt/extra/miroir/volumes/` stay attached as loop devices (one node had
196, most of them leaked), and the miroir agent re-attaches them within about 30 seconds of a
`losetup -d`, even on a drained node. `talosctl upgrade --stage` no longer exists in the 1.13 or
1.14 client.

The procedure that works, per node:

1. `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`.
2. Keep the agent off the node (it tolerates every taint):
   `kubectl -n miroir-system patch ds miroir-agent --type=merge -p '{"spec":{"template":{"spec":{"affinity":{"nodeAffinity":{"requiredDuringSchedulingIgnoredDuringExecution":{"nodeSelectorTerms":[{"matchExpressions":[{"key":"kubernetes.io/hostname","operator":"NotIn","values":["<node>"]}]}]}}}}}}}'`
   and wait for its pod on that node to disappear.
3. From a privileged pod on the node with `hostPID: true` and a `hostPath` mount of `/proc` at
   `/host/proc` (the same shape as the fstrim CronJob in `kubernetes/apps/kube-system/fstrim`),
   run `nsenter --mount=/host/proc/$(pidof kubelet)/ns/mnt` (the kubelet image carries util-linux),
   then `umount` every remaining `.../csi/miroir.home-operations.com/*/globalmount` and
   `losetup -d` every loop whose backing file is under `/var/`.
4. Confirm from the host that no loop is backed by `/var` for about 40 seconds, then
   `talosctl upgrade --nodes <node-ip> --image factory.talos.dev/installer-secureboot/<schematic>:<version> --wait`.
   Teardown then takes seconds.
5. After the node is back: `kubectl -n miroir-system patch ds miroir-agent --type=json -p '[{"op":"remove","path":"/spec/template/spec/affinity"}]'`
   and `kubectl uncordon <node>`.
6. Before touching the next node, wait for Ceph `HEALTH_OK` (`ceph health` in the toolbox) and for
   all three etcd members to be healthy: `talosctl -n <ip-1>,<ip-2>,<ip-3> etcd status` with every
   control-plane address. Each address reports only that node's member, so querying just the node
   you recovered can hide a member that is still down. Kubernetes `Ready` comes well before Ceph and
   etcd have re-converged, and the next control-plane reboot is a quorum risk until they have. Only
   the Ceph half of this gate is automated: the `healthChecks` in the `TalosUpgrade` cover VolSync
   and the `CephCluster`, not etcd, so the etcd check is manual here.
7. When every node is done, delete the tuppr `TalosUpgrade` and let Flux recreate it so it shows
   `Completed`.

If the new UKI is already on the ESP and the teardown still stalls, `talosctl rollback` is a
rollback forward: sd-boot's `Revert()` points the default at the other UKI and reboots, and with
no fallback tag left in META the failure-path revert is a no-op. That boot has no auto-revert.

To see what the shutdown is doing, add a `KmsgLogConfig` document (`url: udp://<other node>:5514`)
pointing at a `hostNetwork` socat pod on another node. Delivery starts on apply and only changes
target on delete plus re-add. Loop attach and detach show up as `loopN: detected capacity change`.

### Applying a config: check the etcd encryption key name

The secretbox key in `KubeEtcdEncryptionConfig` must be named `key2`. That is the name Talos gave the
v1alpha1 `secretboxEncryptionSecret`, and etcd ciphertext is prefixed with the key name. A config
with any other name stops every kube-apiserver from decrypting Secrets (`no matching key was found
for the provided Secretbox transformer`) and every controller that reads Secrets crash-loops. It
happened on 2026-09-03, when the generator used at the time named the key `key1`.
`talos/scripts/render-config.sh` refuses any render that does not carry exactly one `key2`.
Before applying a changed config, save the live one to a file you never print, and dry-run
first. The live config carries the etcd encryption key and every cluster credential, so redirect
it under `umask 077` and keep the file out of Git and out of any transcript:

```bash
MC_DIR="${SCRATCHPAD:-/tmp}/talos-mc" && (umask 077 && mkdir -p "$MC_DIR" \
  && talosctl -n <node-ip> get mc v1alpha1 -o yaml > "$MC_DIR/mc-<node>.yaml")
```

The config is the `.spec` string of that document. Re-applying that saved file is the recovery.
