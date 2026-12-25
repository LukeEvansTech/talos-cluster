# Dragonfly

## Purpose

Dragonfly is the shared Redis-compatible store in the `database` namespace. dragonfly-operator runs
it from the `Dragonfly` CR in `kubernetes/apps/database/dragonfly/cluster/cluster.yaml`: one master
and two replicas, with the password from the `dragonfly` 1Password item.

## Change the password

The servers read the password from `dragonfly-secret` as an environment variable, so a new value
takes effect when the pods restart. Only the apps log in with it: replication and dragonfly-operator
do not (source read at Dragonfly v2.2.1 and operator v1.9.0), so restarted replicas still sync from a
master that has not restarted yet. After changing the 1Password item:

1. Sync the Secret. The time printed must be later than the change:

   ```bash
   kubectl -n database annotate externalsecret dragonfly force-sync=$(date +%s) --overwrite
   kubectl -n database get externalsecret dragonfly -o jsonpath='{.status.refreshTime}{"\n"}'
   ```

2. Restart the replicas, and wait until all three pods are ready:

   ```bash
   kubectl -n database delete pod -l app=dragonfly,role=replica
   kubectl -n database wait sts/dragonfly --for=jsonpath='{.status.readyReplicas}'=3 --timeout=10m
   ```

3. Check that both replicas have copied the data. Nothing is persisted to disk, so do not go on until
   the loop prints `master_link_status:up` and `master_sync_in_progress:0` for two pods:

   ```bash
   for pod in $(kubectl -n database get pod -l app=dragonfly,role=replica -o name); do
     kubectl -n database exec "$pod" -c dragonfly -- \
       sh -c 'REDISCLI_AUTH="$DFLY_requirepass" redis-cli info replication' | grep '^master_'
   done
   ```

4. Restart the master. The operator promotes a replica, and clients have to reconnect. Expect errors
   from them until step 5 is done:

   ```bash
   kubectl -n database delete pod -l app=dragonfly,role=master
   ```

5. Move the clients to the new password. `git grep -l 'key: dragonfly$' kubernetes/apps` lists the
   ExternalSecrets that read the item; force-sync each one as in step 1. Apps with a Reloader
   annotation then restart on their own. LiteLLM needs
   [its own restart](litellm.md#restart-after-a-secret-change), and the ToolHive gateway has no
   annotation either.

## Why there is no Reloader annotation

`spec.ownedObjectsMetadata` and `spec.podMetadata` can both carry the annotation, but it would not
restart the servers reliably. Reloader and `kubectl rollout restart` work by patching the
StatefulSet's pod template. dragonfly-operator (source read at v1.9.0) writes its own template back at
the start of the reconcile that the patch triggers, before it looks for pods to roll. The StatefulSet
also uses the `OnDelete` strategy, so Kubernetes does not roll the pods by itself.
