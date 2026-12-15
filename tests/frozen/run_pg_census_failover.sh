#!/usr/bin/env bash
set -euo pipefail

readonly image='postgres:18.4-trixie'
readonly pgdata='/var/lib/postgresql/18/docker'
readonly run_id="${GITHUB_RUN_ID:-manual}-${GITHUB_RUN_ATTEMPT:-1}"
readonly suffix="${run_id//[^a-zA-Z0-9-]/-}"
readonly primary_name="zmem-census-${suffix}-primary"
readonly standby_name="zmem-census-${suffix}-standby"
readonly network_name="zmem-census-${suffix}"
readonly scratch_root="$(realpath -e -- "${RUNNER_TEMP:?RUNNER_TEMP is required}")"
control="$(mktemp -d -- "$scratch_root/zmem-census-$suffix-XXXXXX")"
readonly control

primary_id=''
standby_id=''
network_id=''
driver_pid=''
cleanup_failed=0

fail() {
    printf 'FAIL: %s\n' "$1" >&2
    exit 1
}

cleanup() {
    local status=$?
    trap - EXIT INT TERM
    set +e

    if [[ -n "$driver_pid" ]] && kill -0 "$driver_pid" 2>/dev/null; then
        kill -TERM "$driver_pid" 2>/dev/null
        for _ in {1..50}; do
            kill -0 "$driver_pid" 2>/dev/null || break
            sleep 0.1
        done
        if kill -0 "$driver_pid" 2>/dev/null; then
            kill -KILL "$driver_pid" 2>/dev/null
        fi
        wait "$driver_pid" 2>/dev/null
    fi

    for container_id in "$standby_id" "$primary_id"; do
        if [[ "$container_id" =~ ^[0-9a-f]{64}$ ]]; then
            if ! docker rm -f -v -- "$container_id" >/dev/null 2>&1 ||
                docker inspect "$container_id" >/dev/null 2>&1; then
                printf 'Owned container removal was not verified.\n' >&2
                cleanup_failed=1
            fi
        fi
    done

    if [[ "$network_id" =~ ^[0-9a-f]{64}$ ]]; then
        if ! docker network rm "$network_id" >/dev/null 2>&1 ||
            docker network inspect "$network_id" >/dev/null 2>&1; then
            printf 'Owned Docker network removal was not verified.\n' >&2
            cleanup_failed=1
        fi
    fi

    if [[ "$control" == "$scratch_root"/zmem-census-* && -d "$control" && ! -L "$control" ]]; then
        rm -rf -- "$control"
        [[ ! -e "$control" ]] || cleanup_failed=1
    else
        cleanup_failed=1
    fi

    if (( cleanup_failed != 0 )); then
        printf 'FAIL: isolated PostgreSQL fixture cleanup was not verified.\n' >&2
        status=1
    else
        printf 'Verified removal of owned PostgreSQL resources and test scratch.\n'
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

mkdir -m 755 -- "$control/certs"
mkdir -m 700 -- "$control/data"

# Keep setup output bounded while allowing normal dependency wheel expansion.
ulimit -f 65536
timeout -k 5s 15s openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
    -keyout "$control/certs/server.key" -out "$control/certs/ca.crt" \
    -subj '/CN=zmem-postgres-census-test' \
    -addext 'subjectAltName=IP:127.0.0.1,DNS:primary'
chmod 644 "$control/certs/ca.crt" "$control/certs/server.key"

cat > "$control/init-primary.sh" <<'INIT'
#!/usr/bin/env bash
set -euo pipefail

cp /run/certs/ca.crt "$PGDATA/server.crt"
cp /run/certs/server.key "$PGDATA/server.key"
chmod 644 "$PGDATA/server.crt"
chmod 600 "$PGDATA/server.key"

cat > "$PGDATA/pg_hba.conf" <<'HBA'
local all all trust
hostssl replication zmem_repl 0.0.0.0/0 scram-sha-256
hostssl all all 0.0.0.0/0 scram-sha-256
hostnossl all all 0.0.0.0/0 reject
HBA
chmod 600 "$PGDATA/pg_hba.conf"

psql -X -U "$POSTGRES_USER" -d postgres -v ON_ERROR_STOP=1 \
    -v replication_password="$REPLICATION_PASSWORD" <<'SQL'
CREATE ROLE zmem_repl WITH REPLICATION LOGIN PASSWORD :'replication_password';
ALTER SYSTEM SET ssl = 'on';
ALTER SYSTEM SET ssl_cert_file = 'server.crt';
ALTER SYSTEM SET ssl_key_file = 'server.key';
SQL
INIT
chmod 755 "$control/init-primary.sh"

readonly replication_password="$(openssl rand -hex 24)"
readonly census_password="$(openssl rand -hex 24)"
network_id="$(docker network create --driver bridge "$network_name")"
[[ "$network_id" =~ ^[0-9a-f]{64}$ ]] || fail 'Docker did not return a valid owned network ID'

primary_id="$(docker run -d \
    --name "$primary_name" \
    --network "$network_id" --network-alias primary \
    --publish 127.0.0.1::5432 \
    --memory=768m --memory-swap=768m --cpus=1 \
    --log-driver=json-file --log-opt max-size=1m --log-opt max-file=1 \
    --env PGDATA="$pgdata" \
    --env POSTGRES_USER=zmem_ci \
    --env POSTGRES_PASSWORD="$census_password" \
    --env POSTGRES_INITDB_ARGS='--auth-host=scram-sha-256' \
    --env REPLICATION_PASSWORD="$replication_password" \
    --mount "type=bind,src=$control/certs,dst=/run/certs,readonly" \
    --mount "type=bind,src=$control/init-primary.sh,dst=/docker-entrypoint-initdb.d/10-census.sh,readonly" \
    "$image" \
    -c wal_level=replica -c max_wal_senders=4 -c max_replication_slots=2 \
    -c wal_keep_size=64MB -c hot_standby=on -c listen_addresses='*')"
[[ "$primary_id" =~ ^[0-9a-f]{64}$ ]] || fail 'Could not identify the owned primary container'

wait_postgres() {
    local container_id=$1
    local deadline=$((SECONDS + 45))
    while (( SECONDS < deadline )); do
        if docker exec "$container_id" pg_isready -q -h 127.0.0.1 -U zmem_ci -d postgres; then
            return 0
        fi
        if [[ "$(docker inspect --format '{{.State.Running}}' "$container_id" 2>/dev/null)" != true ]]; then
            break
        fi
        sleep 0.25
    done
    docker logs --tail 35 "$container_id" 2>&1 | tail -c 12000 || true
    fail 'PostgreSQL container did not become ready within 45 seconds'
}

wait_postgres "$primary_id"

port_for() {
    local container_id=$1
    local mapping
    mapping="$(docker port "$container_id" 5432/tcp)"
    mapping="${mapping#127.0.0.1:}"
    [[ "$mapping" =~ ^[0-9]{1,5}$ ]] || fail 'Docker returned an invalid isolated host port'
    printf '%s' "$mapping"
}
readonly primary_port="$(port_for "$primary_id")"

# The standby starts from an empty ephemeral data directory. Streaming backup
# verifies the primary certificate before writing standby.signal.
standby_id="$(docker run -d \
    --name "$standby_name" \
    --network "$network_id" --network-alias standby \
    --publish 127.0.0.1::5432 \
    --memory=768m --memory-swap=768m --cpus=1 \
    --log-driver=json-file --log-opt max-size=1m --log-opt max-file=1 \
    --env PGDATA="$pgdata" \
    --env REPLICATION_PASSWORD="$replication_password" \
    --mount "type=bind,src=$control/certs,dst=/run/certs,readonly" \
    --entrypoint bash "$image" -ec '
        install -d -m 700 -o postgres -g postgres "$PGDATA"
        passfile=/var/lib/postgresql/.census-repl-pass
        umask 077
        printf "primary:5432:replication:zmem_repl:%s\n" "$REPLICATION_PASSWORD" > "$passfile"
        chown postgres:postgres "$passfile"
        gosu postgres timeout -k 3s 35s pg_basebackup \
            --dbname="host=primary port=5432 user=zmem_repl dbname=replication sslmode=verify-full sslrootcert=/run/certs/ca.crt connect_timeout=3 passfile=$passfile" \
            --pgdata="$PGDATA" --wal-method=stream --write-recovery-conf \
            --create-slot --slot=zmem_census_standby
        exec gosu postgres postgres -D "$PGDATA" -c listen_addresses="*" -c hot_standby=on
    ')"
[[ "$standby_id" =~ ^[0-9a-f]{64}$ ]] || fail 'Could not identify the owned standby container'

wait_postgres "$standby_id"
readonly standby_port="$(port_for "$standby_id")"

export PG_CENSUS_PRIMARY_DSN="host=127.0.0.1 port=$primary_port dbname=postgres user=zmem_ci password=$census_password sslmode=verify-full sslrootcert=$control/certs/ca.crt connect_timeout=3"
export PG_CENSUS_STANDBY_DSN="host=127.0.0.1 port=$standby_port dbname=postgres user=zmem_ci password=$census_password sslmode=verify-full sslrootcert=$control/certs/ca.crt connect_timeout=3"
export PG_CENSUS_CA="$control/certs/ca.crt"
export PG_CENSUS_CONTROL="$control/data"

readonly stdout_log="$control/data/driver.stdout"
readonly stderr_log="$control/data/driver.stderr"
(
    ulimit -f 128
    ulimit -v 3145728
    export MALLOC_ARENA_MAX=2
    exec timeout -k 5s 125s python -B -X utf8 tests/frozen/run_pg_census_gateway.py
) > "$stdout_log" 2> "$stderr_log" &
driver_pid=$!

wait_marker() {
    local marker=$1
    local timeout_seconds=$2
    local deadline=$((SECONDS + timeout_seconds))
    while (( SECONDS < deadline )); do
        if [[ -f "$control/data/$marker" && ! -L "$control/data/$marker" ]]; then
            return 0
        fi
        if ! kill -0 "$driver_pid" 2>/dev/null; then
            wait "$driver_pid" || true
            break
        fi
        sleep 0.1
    done
    if [[ -f "$stdout_log" ]]; then
        tail -c 12000 "$stdout_log" || true
    fi
    if [[ -f "$stderr_log" ]]; then
        tail -c 12000 "$stderr_log" >&2 || true
    fi
    fail "Gateway driver did not reach $marker within $timeout_seconds seconds"
}

wait_marker ready-to-fence 40
timeout -k 5s 8s docker stop --time 5 "$primary_id" >/dev/null
[[ "$(docker inspect --format '{{.State.Running}}' "$primary_id")" == false ]] || fail 'Primary container was not stopped and fenced'
if timeout -k 2s 3s bash -c 'exec 3<>/dev/tcp/127.0.0.1/"$1"' _ "$primary_port" 2>/dev/null; then
    fail 'Fenced primary still accepts connections'
fi
touch "$control/data/primary-fenced"

wait_marker ready-to-promote 40
timeout -k 5s 12s docker exec -u postgres "$standby_id" pg_ctl -D "$pgdata" promote -w -t 8
promoted=false
for _ in {1..60}; do
    if [[ "$(docker exec -u postgres "$standby_id" psql -XqAt -h /var/run/postgresql -U zmem_ci -d postgres -c 'SELECT pg_is_in_recovery()::text')" == false ]]; then
        promoted=true
        break
    fi
    sleep 0.1
done
[[ "$promoted" == true ]] || fail 'Standby did not leave recovery after promotion'
touch "$control/data/standby-promoted"

driver_deadline=$((SECONDS + 45))
while (( SECONDS < driver_deadline )) && kill -0 "$driver_pid" 2>/dev/null; do
    sleep 0.1
done
if kill -0 "$driver_pid" 2>/dev/null; then
    fail 'Gateway driver exceeded 45 seconds after promotion'
fi
driver_status=0
wait "$driver_pid" || driver_status=$?
driver_pid=''

for log in "$stdout_log" "$stderr_log"; do
    [[ -f "$log" ]] || fail 'Gateway driver did not produce bounded logs'
    [[ "$(wc -c < "$log")" -le 131072 ]] || fail 'Gateway driver output exceeded 128 KiB'
done
cat "$stdout_log"
if [[ -s "$stderr_log" ]]; then
    cat "$stderr_log" >&2
fi
(( driver_status == 0 )) || fail 'Gateway driver failed after promotion'
