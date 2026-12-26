#!/bin/bash
# Restores each live database's newest hourly dump into a throwaway server.
# Prints an ok or FAILED line per database and exits 1 on any failure.
# Two steps, because a dump can run code as it loads: "list" reads the live server and writes to
# LIVE; the restore holds no password.
set -o errexit -o nounset -o pipefail

DUMPS=${DUMPS:-/backups/last}
WORK=${WORK:-/restore}
LIVE=${LIVE:-/live}
LOGIN=${LOGIN:-/login}
MAX_AGE_MINUTES=${MAX_AGE_MINUTES:-360}

# The script's own queries use system catalogs only.
FIXED_PATH='-c search_path=pg_catalog'

# Terse errors: psql's CONTEXT lines quote the row being loaded, and this log is shipped off the pod.
live() { PGOPTIONS=$FIXED_PATH PGPASSWORD=$(<"$LOGIN/password") psql -h "$POSTGRES_HOST" -U "$(<"$LOGIN/username")" -AtqX -v ON_ERROR_STOP=1 -v VERBOSITY=terse "$@"; }
# For the dumps, which set their own search_path; the script's own statements go through scratch.
load() { psql -h "$WORK" -U postgres -AtqX -v ON_ERROR_STOP=1 -v VERBOSITY=terse "$@"; }
scratch() { PGOPTIONS=$FIXED_PATH load "$@"; }

# No leading zero, which bash arithmetic reads as octal, and short enough not to overflow it.
is_count() { [[ "$1" =~ ^(0|[1-9][0-9]{0,8})$ ]]; }

COUNT_TABLES="SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"

restore() {
    local db=$1 want=$2 files dump footer got
    if ! is_count "$want"; then
        echo "$db: the live table count is not a number"
        return 1
    fi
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
    if ! zcat "$dump" | load -d postgres >/dev/null; then
        echo "$db: the dump did not load"
        return 1
    fi
    got=$(scratch -d "$db" -c "$COUNT_TABLES") || return 1
    if ! is_count "$got"; then
        echo "$db: the restored table count is not a number"
        return 1
    fi
    # Not equality: a migration since the dump changes the live count.
    if ((got * 2 < want)); then
        echo "$db: restored only $got tables, the live database has $want"
        return 1
    fi
    scratch -d postgres -v db="$db" <<<'DROP DATABASE :"db";' || return 1
    echo "ok $db: $got tables restored, $want live"
}

if [[ "${1:-}" == list ]]; then
    databases=$(live -d postgres -c "SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate AND datname <> 'postgres' ORDER BY datname")
    if [[ -z "$databases" ]]; then
        echo "FAILED: the live server listed no databases"
        exit 1
    fi
    live -d postgres -c "SELECT format('CREATE ROLE %I;', rolname) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname <> 'postgres'" >"$LIVE/roles.sql"
    while read -r db; do
        count=$(live -d "$db" -c "$COUNT_TABLES" </dev/null)
        if ! is_count "$count"; then
            echo "FAILED $db: the live table count is not a number" >&2
            exit 1
        fi
        echo "$count $db"
    done <<<"$databases" >"$LIVE/databases"
    exit 0
fi

initdb --pgdata="$WORK/data" --username=postgres --auth=trust --encoding=UTF8 --locale=C --no-sync >/dev/null
# No parallel index builds: they need more shared memory than a pod's 64MB /dev/shm.
pg_ctl start --pgdata="$WORK/data" --wait --silent --log="$WORK/server.log" --options="-c listen_addresses='' -c unix_socket_directories='$WORK' -c fsync=off -c max_parallel_maintenance_workers=0"
trap 'pg_ctl stop --pgdata="$WORK/data" --mode=immediate --silent' EXIT

scratch -d postgres <"$LIVE/roles.sql"

failed=0
while read -r want db; do
    if ! restore "$db" "$want"; then
        echo "FAILED $db"
        failed=1
    fi
done <"$LIVE/databases"
exit "$failed"
