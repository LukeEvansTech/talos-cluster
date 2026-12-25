# CloudNative-PG PostgreSQL 18 implementation

## Overview

A CloudNative-PG deployment of PostgreSQL 18 with high availability, two backup strategies, monitoring, and connection pooling.

## Architecture

### Directory structure

```text
cloudnative-pg/
├── README.md                 # This file
├── ks.yaml                   # Flux Kustomizations (deployment orchestration)
├── app/                      # CloudNative-PG Operator
│   ├── externalsecret.yaml   # 1Password integration for credentials
│   ├── helmrelease.yaml      # Operator deployment (v0.23.0)
│   ├── ocirepository.yaml    # OCI source for operator chart
│   └── kustomization.yaml
├── cluster/                  # PostgreSQL 18 Cluster
│   ├── cluster.yaml          # Main cluster config (3 instances, 20Gi, PG18)
│   ├── scheduledbackup.yaml  # Daily Barman Cloud S3 backups
│   ├── pooler.yaml           # pgBouncer connection pooling
│   ├── podmonitor.yaml       # Prometheus metrics collection
│   ├── prometheusrule.yaml   # 7 critical alerts
│   ├── gatus.yaml            # TCP health checks
│   ├── service.yaml          # LoadBalancer at <example-peer-ip>
│   └── kustomization.yaml
└── backup/                   # NFS Database Dumps
    ├── helmrelease.yaml      # Daily cronjob (2 AM)
    ├── ocirepository.yaml    # bjw-s app-template chart
    └── kustomization.yaml
```

## Design decisions

### PostgreSQL configuration

- **Version**: PostgreSQL 18.0 (latest stable)
- **Instances**: 3 for high availability with automatic failover
- **Storage**: 200Gi using `miroir-local`
- **Resources**: 500m CPU / 2Gi memory requests, 4Gi memory limit
- **Tuning**: mixed-workload tuning with `max_connections: 300`, `shared_buffers: 512MB`, `effective_cache_size: 1536MB`, transaction-level checkpoint completion

### Backup strategy

We implemented a **dual backup approach** for redundancy:

#### 1. Barman Cloud (S3/Garage) - primary

- **Method**: Continuous WAL archiving via Barman Object Store
- **Schedule**: Daily scheduled backups via `ScheduledBackup` CR
- **Retention**: 30 days
- **Compression**: bzip2 for both WAL and data
- **Performance**: 8 parallel WAL transfers, 2 parallel data jobs
- **Location**: `s3://cnpg/` at `http://garage.storage.svc.cluster.local:3900` (in-cluster Garage)
- **Use Case**: Point-in-time recovery (PITR), cluster bootstrap/migration

#### 2. NFS database dumps - secondary

- **Method**: `pg_dump` via tiredofit/docker-db-backup
- **Schedule**: Daily at 2 AM (cronjob)
- **Retention**: 7 days (10080 minutes)
- **Compression**: gzip level 9
- **Location**: NAS via NFS mount at `/backups/database/postgresql`
- **Use Case**: Simple database-level restores, offsite backups

**Why Both?**

- Barman provides PITR and cluster-level recovery
- NFS dumps provide simple SQL-level restores and additional redundancy
- Different failure domains (object storage vs. file storage)

### Connection pooling

- **Pooler**: pgBouncer (3 instances for HA)
- **Mode**: Transaction-level pooling
- **Capacity**: 1000 max client connections, 100 default pool size
- **Monitoring**: PodMonitor enabled for metrics

### Monitoring stack

#### Metrics collection

- **PodMonitor**: scrapes PostgreSQL metrics from all instances
- **Metrics port**: the standard CNPG metrics endpoint
- **Label relabeling**: converts `cluster` → `cnpg_cluster` for clarity

#### Alerting (PrometheusRule)

Seven critical alerts configured:

1. **LongRunningTransaction**: Transactions > 5 minutes
2. **BackendsWaiting**: Backends waiting > 5 minutes
3. **PGDatabase**: Transaction age > 300M (vacuum/wraparound risk)
4. **PGReplication**: Replication lag > 5 minutes
5. **LastFailedArchiveTime**: WAL archiving failures
6. **DatabaseDeadlockConflicts**: > 10 deadlocks in the last hour
7. **ReplicaFailingReplication**: Replica replication failures

#### Health checks

- **Gatus**: TCP connectivity checks every minute
- **Endpoint**: `postgres18-rw.database.svc.cluster.local:5432`
- **Alerts**: Gotify notifications on failure

#### Dashboards

- **Grafana**: Auto-deployed with operator (`grafanaDashboard.create: true`)

### External access

- **Service Type**: LoadBalancer
- **IP**: `${SVC_POSTGRES_ADDR}` (configured via cluster-secrets)
- **DNS**: `postgres18.${SECRET_DOMAIN_INT}` (External DNS)
- **Target**: Primary instance only (read-write)

## Deployment flow

Flux will deploy components in this order (via `dependsOn`):

```text
1. external-secrets-onepassword (pre-existing)
   ↓
2. cloudnative-pg (operator)
   ↓ (also depends on miroir)
3. cloudnative-pg-cluster (PostgreSQL 18)
   ↓
4. cloudnative-pg-backup (NFS cronjob)
```

Each Flux Kustomization has:

- 1h reconciliation interval
- 2m retry interval
- 5m timeout
- Health checks on the Cluster CR

## Pre-deployment requirements

Before merging/deploying, you **must** complete:

### 1. 1Password Configuration

Create a vault item named **`cloudnative-pg`** with:

```text
POSTGRES_SUPER_USER: postgres
POSTGRES_SUPER_PASS: <generate-strong-password>
```

**Note**: S3 credentials are pulled from the existing `garage` vault item and mapped
onto `AWS_*` keys by the ExternalSecret template:

- `CNPG_ACCESS_KEY_ID` → `AWS_ACCESS_KEY_ID`
- `CNPG_SECRET_ACCESS_KEY` → `AWS_SECRET_ACCESS_KEY`

### 2. NFS backup configuration

Edit `backup/helmrelease.yaml` lines 105-106:

```yaml
backups:
  type: nfs
  server: nas01.${SECRET_DOMAIN_INT} # TODO: Replace with your NAS
  path: /mnt/data/backup # TODO: Replace with your NFS path
```

**Required**:

- NFS server must be accessible from the cluster
- Export path must exist and be writable
- Verify with: `showmount -e <nas-server>`

### 3. Garage S3 bucket

Create the S3 bucket in the in-cluster Garage:

```bash
# From a garage pod (kubectl -n storage exec deploy/garage -- ...)
garage bucket create cnpg
garage bucket allow --read --write cnpg --key cnpg-key
```

Verify credentials in the `garage` 1Password item have access to the `cnpg` bucket.

## Post-deployment verification

### Check operator

```bash
kubectl get pods -n database -l app.kubernetes.io/name=cloudnative-pg
# Expected: 2 operator pods (replicaCount: 2)
```

### Check cluster

```bash
# Cluster status
kubectl get cluster -n database postgres18
# Expected: STATUS=Cluster in healthy state (3/3)

# Pod status
kubectl get pods -n database -l cnpg.io/cluster=postgres18
# Expected: 3 pods running (postgres18-1, postgres18-2, postgres18-3)

# Check which is primary
kubectl get cluster -n database postgres18 -o jsonpath='{.status.currentPrimary}'
```

### Check pooler

```bash
kubectl get pooler -n database
kubectl get pods -n database -l cnpg.io/pooler=postgres18-pgbouncer-rw
# Expected: 3 pgbouncer pods
```

### Check backups

```bash
# Scheduled backup
kubectl get scheduledbackup -n database
# Expected: postgres18 (next run time shown)

# Actual backups
kubectl get backup -n database
# Expected: After first daily run, backups listed

# NFS backup cronjob
kubectl get cronjob -n database
# Expected: postgres18-backup-postgres-backup
```

### Test connectivity

#### Internal (via service)

```bash
kubectl run -it --rm psql --image=postgres:18 --restart=Never -- \
  psql -h postgres18-rw.database.svc.cluster.local -U postgres -d postgres
```

#### External (via LoadBalancer)

```bash
psql -h <node-ip> -U postgres -d postgres
# Or via DNS
psql -h postgres18.${SECRET_DOMAIN_INT} -U postgres -d postgres
```

### Check monitoring

```bash
# Prometheus metrics
kubectl port-forward -n database postgres18-1 9187:9187
curl localhost:9187/metrics | grep cnpg

# Gatus status
# Check your Gatus dashboard for postgres18 endpoint

# Prometheus alerts
# Check AlertManager for any firing CloudNative-PG alerts
```

## Accessing the database

### Connection strings

#### Read-write (primary)

```bash
# Via service
postgres://postgres:<password>@postgres18-rw.database.svc.cluster.local:5432/postgres

# Via LoadBalancer
postgres://postgres:<password>@<example-peer-ip>:5432/postgres

# Via pooler (recommended for apps)
postgres://postgres:<password>@postgres18-pgbouncer-rw.database.svc.cluster.local:5432/postgres
```

#### Read-only (replicas)

```bash
postgres://postgres:<password>@postgres18-ro.database.svc.cluster.local:5432/postgres
```

### Creating databases/users

```bash
# Connect to primary
kubectl exec -it -n database postgres18-1 -- psql -U postgres

# Create database
CREATE DATABASE myapp;

# Create user
CREATE USER myapp_user WITH PASSWORD 'secure_password';
GRANT ALL PRIVILEGES ON DATABASE myapp TO myapp_user;
```

## Backup & recovery

### Manual backup (Barman)

```bash
# Trigger backup immediately
kubectl create -f - <<EOF
apiVersion: postgresql.cnpg.io/v1
kind: Backup
metadata:
  name: postgres18-manual-$(date +%Y%m%d-%H%M%S)
  namespace: database
spec:
  cluster:
    name: postgres18
  method: barmanObjectStore
EOF

# Check backup status
kubectl get backup -n database
```

### Restore from Barman backup

To restore from a backup, modify `cluster/cluster.yaml`:

```yaml
spec:
  bootstrap:
    recovery:
      source: postgres18
      recoveryTarget:
        targetTime: "2025-11-13 12:00:00.00000+00" # PITR
  externalClusters:
    - name: postgres18
      barmanObjectStore:
        destinationPath: s3://cloudnative-pg/
        endpointURL: https://${SECRET_STORAGE_SERVER}:9000
        s3Credentials:
          accessKeyId:
            name: cloudnative-pg-secret
            key: AWS_ACCESS_KEY_ID
          secretAccessKey:
            name: cloudnative-pg-secret
            key: AWS_SECRET_ACCESS_KEY
        wal:
          compression: bzip2
```

### Restore from NFS dump

The hourly job (`backup/helmrelease.yaml`) writes one gzipped SQL file per database to the NFS share, under
`/mnt/pool/backups/postgres`: `last/<database>-YYYYMMDD-HHMMSS.sql.gz` for the last day, and older ones in `daily/`,
`weekly/` and `monthly/`.

**A dump can run code as it loads.** So the superuser only creates an empty database, and the dump loads over a
connection that logs in as the role that owns that database. Do not load a dump with `psql -U postgres`, and do not use
`SET ROLE` in a superuser session in place of the login.

Run all steps in one shell (Bash or Zsh), on a machine that has `kubectl` access and can read the share. The example
restores `coder`. For a trial run, set `TARGET` to a new name such as `coder_scratch`, skip the two blocks marked "Not
for a trial run", and drop the scratch database at the end.

#### 1. Set the names

```bash
TENANT=coder   # the tenant file's name: tenants/coder.yaml, Secret coder-pg
ROLE=coder     # the role and database name in that file (domainlocker.yaml has domain_locker)
TARGET="$ROLE" # the database to load into
DUMP=/mnt/pool/backups/postgres/last/coder-YYYYMMDD-HHMMSS.sql.gz
PRIMARY=$(kubectl get cluster -n database postgres18 -o jsonpath='{.status.currentPrimary}')
set -o pipefail

# For the statements typed below. It passes no stdin, so a dump cannot go through it.
superuser() {
  kubectl exec -n database "$PRIMARY" -c postgres -- psql -U postgres -X -v ON_ERROR_STOP=1 "$@"
}
```

#### 2. Check the dump

```bash
# Must print 1. pg_dump writes this line last, so a dump cut short lacks it.
gunzip <"$DUMP" | tail -n 20 | grep -c 'PostgreSQL database dump complete'

# The statements that step 4 leaves out (except OWNER TO), and the extensions
gunzip <"$DUMP" |
  grep -E '^(CREATE DATABASE|ALTER DATABASE|ALTER ROLE|CREATE EXTENSION|GRANT|REVOKE|ALTER DEFAULT PRIVILEGES) '
```

#### 3. Create the empty database

Not for a trial run: stop the app, then keep the current database under another name.

```bash
# The app's own Kustomization, Deployments and namespace
flux suspend ks coder -n default
kubectl scale deploy coder -n default --replicas 0

superuser -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$TARGET'" \
  -c "ALTER DATABASE \"$TARGET\" RENAME TO \"${TARGET}_old\""
```

Create the new one. It takes the cluster's default encoding and locale; if the dump's `CREATE DATABASE` line names
others, add them here. The grants are the ones that the operator and the tenant file give a new database.

```bash
superuser -c "CREATE DATABASE \"$TARGET\" OWNER \"$ROLE\" TEMPLATE template0" \
  -c "REVOKE CONNECT ON DATABASE \"$TARGET\" FROM PUBLIC" \
  -c "GRANT CONNECT ON DATABASE \"$TARGET\" TO pgbackup, cnpg_metrics_exporter"
```

If the tenant file has an `extensions:` list (only `securo.yaml`, with `vector`), create those now, because the tenant
role cannot. The dump's own `CREATE EXTENSION IF NOT EXISTS` then skips them.

```bash
superuser -d "$TARGET" -c 'CREATE EXTENSION vector WITH SCHEMA public'
```

#### 4. Load the dump as the tenant role

```bash
# psql in the primary pod, logged in as the tenant role. Reads SQL on stdin. The password goes
# ahead of it on stdin, which keeps it off every command line.
tenant() {
  {
    kubectl get secret -n database "${TENANT}-pg" -o jsonpath='{.data.password}' | base64 -d
    echo
    cat
  } | kubectl exec -i -n database "$PRIMARY" -c postgres -- bash -c '
    IFS= read -r PGPASSWORD
    export PGPASSWORD
    exec psql -h 127.0.0.1 -U "$1" -d "$2" -w -Xq -v ON_ERROR_STOP=1 -v VERBOSITY=terse
  ' _ "$ROLE" "$TARGET"
}

# The dump without \connect and the database, owner and ACL statements. Table data passes unchanged.
dump_sql() {
  gunzip <"$DUMP" | LC_ALL=C awk '
    copying { print; if ($0 == "\\.") copying = 0; next }
    /^COPY .* FROM stdin;$/ { copying = 1 }
    /^\\connect / { next }
    /^(CREATE|DROP|ALTER) DATABASE / { next }
    /^ALTER ROLE .* IN DATABASE / { next }
    /^ALTER .* OWNER TO [^ ]+;$/ { next }
    /^(GRANT|REVOKE|ALTER DEFAULT PRIVILEGES) / { next }
    /^(SET|RESET) SESSION AUTHORIZATION/ { next }
    /^COMMENT ON EXTENSION / { next }
    { print }
  '
}

# Must show the tenant role and "off". Stop here if it does not.
tenant <<<"SELECT session_user, current_setting('is_superuser') AS superuser;"

dump_sql | tenant >/dev/null && echo "loaded $TARGET"
```

The load stops at the first error, as the restore test does, and then does not print `loaded`. To start again, run
`superuser -c "DROP DATABASE \"$TARGET\""` and go back to the `CREATE DATABASE` block. If the error is
`permission denied to create extension`, also create that extension there, as for `vector`.

`COMMENT ON EXTENSION` is left out because only the owner of an extension can run it. Every object now belongs to the
tenant role, and `pgbackup` reads it through `pg_read_all_data`. If step 2 listed a `GRANT` to any other role, or an
`ALTER DATABASE … SET` that the app needs, run it through `tenant`.

#### 5. Check the result and start the app

```bash
COUNT_TABLES="SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema');"
tenant <<<"$COUNT_TABLES"
```

Not for a trial run: compare with the old database, then start the app.

```bash
(TARGET="${ROLE}_old" && tenant <<<"$COUNT_TABLES")

kubectl scale deploy coder -n default --replicas 1
flux resume ks coder -n default
```

When the app works, drop the database you no longer need. Until then the hourly job dumps it too.

```bash
superuser -c "DROP DATABASE \"${ROLE}_old\"" # or "${ROLE}_scratch" after a trial run
```

## Troubleshooting

### Cluster won't start

```bash
# Check operator logs
kubectl logs -n database -l app.kubernetes.io/name=cloudnative-pg

# Check cluster events
kubectl describe cluster -n database postgres18

# Check pod logs
kubectl logs -n database postgres18-1
```

### Backup failures

```bash
# Check scheduled backup
kubectl describe scheduledbackup -n database postgres18

# Check backup CR events
kubectl get backup -n database
kubectl describe backup -n database <backup-name>

# Verify S3 credentials
kubectl get secret -n database cloudnative-pg-secret -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
```

### Replication issues

```bash
# Check replication status
kubectl exec -n database postgres18-1 -- psql -U postgres -c \
  "SELECT * FROM pg_stat_replication;"

# Check cluster status
kubectl get cluster -n database postgres18 -o yaml
```

## Maintenance

### Upgrading PostgreSQL

CloudNative-PG supports in-place major version upgrades:

1. Update `imageName` in `cluster/cluster.yaml`
2. Set `primaryUpdateStrategy: unsupervised` (already set)
3. Apply changes - operator handles rolling upgrade

### Scaling instances

```bash
# Edit cluster
kubectl edit cluster -n database postgres18

# Change instances: 3 -> 5
spec:
  instances: 5
```

### Vacuuming

CloudNative-PG includes autovacuum by default. For manual vacuum:

```bash
kubectl exec -n database postgres18-1 -- psql -U postgres -d mydb -c "VACUUM ANALYZE;"
```

## References

### Implementation sources

This implementation is based on:

- [drag0n141/home-ops](https://github.com/drag0n141/home-ops/tree/master/kubernetes/apps/database/cloudnative-pg) - Primary reference for cluster config
- [jfroy/flatops](https://github.com/jfroy/flatops/tree/main/kubernetes/apps/database/cnpg) - PodMonitor configuration
- Previous implementation: [talos-cluster-pw](https://github.com/LukeEvansTech/talos-cluster-pw/tree/main/kubernetes/apps/database/cloudnative-pg)

### Documentation

- [CloudNative-PG Official Docs](https://cloudnative-pg.io/)
- [CloudNative-PG GitHub](https://github.com/cloudnative-pg/cloudnative-pg)
- [Backup & Recovery Guide](https://cloudnative-pg.io/documentation/current/backup_recovery/)
- [Monitoring Guide](https://cloudnative-pg.io/documentation/current/monitoring/)

## Notes

- **Storage Class**: Using `miroir-local` - data is local to nodes (loopfile-backed, size-enforced)
- **Network Policy**: Not implemented - assume cluster network isolation
- **TLS**: Not configured - rely on cluster network security (consider adding for production)
- **Resource Limits**: Conservative - adjust based on workload monitoring
- **Timezone**: Backup cronjob uses `America/New_York`

## Next steps

After successful deployment:

1. Monitor cluster health for 24h
2. Verify first backup completes successfully (S3 + NFS)
3. Test restore procedure in non-prod namespace
4. Create application databases/users
5. Update app configurations to use pooler endpoint
6. Consider adding TLS for external connections
7. Tune PostgreSQL parameters based on workload
8. Set up backup restore testing schedule
