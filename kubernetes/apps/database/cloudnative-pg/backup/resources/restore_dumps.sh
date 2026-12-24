#!/bin/bash
# Restores each live database's newest hourly dump into a throwaway server.
# Prints an ok or FAILED line per database and exits 1 on any failure.
set -o errexit -o nounset -o pipefail

DUMPS=${DUMPS:-/backups/last}
WORK=${WORK:-/restore}
MAX_AGE_MINUTES=${MAX_AGE_MINUTES:-360}

# Terse errors: psql's CONTEXT lines quote the row being loaded, and this log is shipped off the pod.
live() { psql -h "$POSTGRES_HOST" -U "$POSTGRES_USER" -AtqX -v ON_ERROR_STOP=1 -v VERBOSITY=terse "$@"; }
scratch() { env -u PGPASSWORD psql -h "$WORK" -U postgres -AtqX -v ON_ERROR_STOP=1 -v VERBOSITY=terse "$@"; }

COUNT_TABLES="SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"

restore() {
    local db=$1 files dump footer want got
    files=("$DUMPS/$db"-????????-??????.sql.gz)
    dump=${files[-1]}
    if [[ ! -e "$dump" ]]; then
        echo "$db: no dump found"
        return 1
    fi
    if [[ -z "$(find "$dump" -mmin "-$MAX_AGE_MINUTES")" ]]; then
        echo "$db: newest dump is older than $MAX_AGE_MINUTES minutes"
        return 1
    fi
    # pg_dump writes this line last, so a dump cut short by a dead connection lacks it.
    footer=$(zcat "$dump" | tail -n 20 | grep -c 'PostgreSQL database dump complete') || true
    if [[ "$footer" != 1 ]]; then
        echo "$db: dump is truncated or unreadable"
        return 1
    fi
    # The dump opens with DROP DATABASE, which needs something to drop.
    scratch -d postgres -v db="$db" <<<'CREATE DATABASE :"db";' || return 1
    if ! zcat "$dump" | scratch -d postgres >/dev/null; then
        echo "$db: the dump did not load"
        return 1
    fi
    want=$(live -d "$db" -c "$COUNT_TABLES") || return 1
    got=$(scratch -d "$db" -c "$COUNT_TABLES") || return 1
    # Not equality: a migration since the dump changes the live count.
    if ((want > 0 && got == 0)); then
        echo "$db: restored no tables, the live database has $want"
        return 1
    fi
    scratch -d postgres -v db="$db" <<<'DROP DATABASE :"db";' || return 1
    echo "ok $db: $got tables restored, $want live"
}

export PGPASSWORD=$POSTGRES_PASSWORD
databases=$(live -d postgres -c "SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate AND datname <> 'postgres' ORDER BY datname")
roles=$(live -d postgres -c "SELECT format('CREATE ROLE %I;', rolname) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'postgres'")
if [[ -z "$databases" ]]; then
    echo "FAILED: the live server listed no databases"
    exit 1
fi

initdb --pgdata="$WORK/data" --username=postgres --auth=trust --encoding=UTF8 --locale=C --no-sync >/dev/null
# No parallel index builds: they need more shared memory than a pod's 64MB /dev/shm.
pg_ctl start --pgdata="$WORK/data" --wait --silent --log="$WORK/server.log" --options="-c listen_addresses='' -c unix_socket_directories='$WORK' -c fsync=off -c max_parallel_maintenance_workers=0"
trap 'pg_ctl stop --pgdata="$WORK/data" --mode=immediate --silent' EXIT

scratch -d postgres <<<"$roles"

failed=0
while read -r db; do
    if ! restore "$db"; then
        echo "FAILED $db"
        failed=1
    fi
done <<<"$databases"
exit "$failed"
