# Talos machine configuration

The machine configuration of every node, as plain templates. Nothing applies this directory
automatically: the recipes render it on demand and `talosctl` pushes it to a node.

| Path                             | Purpose                                                         |
| -------------------------------- | --------------------------------------------------------------- |
| `cluster.yaml.j2`                | Documents for every node                                        |
| `controlplane.yaml.j2`           | Control-plane documents                                         |
| `nodes/controlplane/<node>.yaml` | Install disk and uplink of one node                             |
| `talenv.yaml`                    | Talos version, Kubernetes version and installer image           |
| `scripts/render-config.sh`       | Renders and merges the three layers, and refuses unsafe results |

`minijinja-cli` fills in the two templates from the `talsecret` document in 1Password, then
`talosctl machineconfig patch` merges the layers in the order above. Documents with the same kind
and name are merged; the rest are appended. The pinned `talosctl` parses the documents, so move it
to a new Talos minor before using a document that minor adds.

## Recipes

```bash
just talos validate                    # render and validate every node with throwaway secrets
just talos apply-node <node> --dry-run # show what would change on the node, and if it needs a reboot
just talos apply-node <node>           # render and apply
just talos render-config <node>        # the full config on stdout; it holds every cluster credential
just talos gen-talosconfig             # rebuild the talosconfig client file
```

`<node>` is a node name or its address. A dry run can print credentials when one of them changes,
so do not keep its output.

## What the render refuses

- An empty secrets bundle, a key the bundle does not have, or a LUKS passphrase under 32 characters.
- An etcd encryption key not named `key2`. See
  [Talos upgrades](../docs/docs/operations/talos-upgrades.md#applying-a-config-check-the-etcd-encryption-key-name).
- A `STATE` or `EPHEMERAL` volume without both LUKS slots. Set `TALOS_RESEAL_TPM=1` to leave out the
  TPM slot during the recovery in
  [KB-207](../docs/docs/troubleshooting/kb/207-tpm-luks-slot-survives-bios-secure-boot-wipe.md).
  The passphrase slot is always required.
- Anything `talosctl validate` rejects.

## Gotchas

- `machine.ca` and `cluster.ca` merge as one unit of certificate and key. A layer that sets only
  `key` blanks `crt`, so `controlplane.yaml.j2` repeats it.
- A `minijinja-cli` error quotes the values near the failing line. The script keeps only the first
  line of the error for that reason.

## NFS client options

`/etc/nfsmount.conf` raises NFS client parallelism for the NAS mounts. Inline `nfs:` pod volumes
can't carry `mountOptions`, so this file is the only place to set `nconnect`; without it every mount
shares the kernel default of one TCP connection per client/server pair. `nconnect` is per
(client, server), not per mount, so it multiplies across the fleet; 8 keeps total connections well
under the NAS's 48 nfsd threads, with room to go to the kernel ceiling of 16 later.

Only the options that change something are set: `vers=4.2`, `hard` and `rsize`/`wsize=1048576` are
already what the kernel negotiates here (confirmed in `/proc/mounts`), and pinning `nfsvers=4.2`
would force-break any NFSv3 mount, which the NAS still offers. `nolock=true` is inert for the NFSv4.x
mounts made here but matters on a v3 fallback. `noresvport` sources connections from unprivileged
ports, so a reconnect is not starved of privileged ports stuck in `TIME_WAIT`; the NAS export allows
non-root source ports.
