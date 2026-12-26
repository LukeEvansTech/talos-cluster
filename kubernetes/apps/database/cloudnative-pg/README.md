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

```bash
# List available backups on NAS
ls -lh /mnt/data/backup/database/postgresql/

# Restore specific database
gunzip < /mnt/data/backup/database/postgresql/mydb_YYYYMMDD.sql.gz | \
  kubectl exec -i postgres18-1 -n database -- psql -U postgres -d mydb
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
- **Network Policy**: `kubernetes/apps/database/netpol.yaml` admits the app namespaces on port 5432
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
