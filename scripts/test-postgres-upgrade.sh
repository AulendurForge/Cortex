#!/usr/bin/env bash
# Exercise PG16 in disposable storage, including a Debian volume round trip.
# Usage: bash scripts/test-postgres-upgrade.sh [candidate-image] [old-image]
set -euo pipefail
cd "$(dirname "$0")/.."
source versions.env
candidate=${1:-$POSTGRES_IMAGE}
previous=${2:-$(sed -n 's/^ARG BASE_IMAGE=//p' infra/Dockerfile.postgres-debian)}
export POSTGRES_PASSWORD="$(openssl rand -hex 32)" POSTGRES_USER=cortex
export PGPASSWORD="$POSTGRES_PASSWORD"
volume=$(docker volume create)
db=""
stop_db() {
    if [[ -n "$db" ]]; then
        docker stop -t 30 "$db" >/dev/null
        docker rm -v "$db" >/dev/null
        db=""
    fi
}
cleanup() {
    stop_db
    docker volume rm "$volume" >/dev/null
}
trap cleanup EXIT

start_db() {
    local image="$1"; shift
    db=$(docker run -d --pull never --network none --security-opt no-new-privileges \
        -e POSTGRES_PASSWORD -e POSTGRES_USER -v "$volume:/var/lib/postgresql/data" \
        "$@" "$image")
    echo "$image $db"
    for _ in {1..60}; do
        # Require the final server, not initdb's temporary Unix socket.
        if docker exec "$db" pg_isready -q -U cortex -h 127.0.0.1; then
            docker exec "$db" sh -ec 'test "$(awk "/^Uid:/ {print \$2}" /proc/1/status)" = "$(id -u postgres)"'
            return
        fi
        sleep 1
    done
    echo "PostgreSQL failed to become ready" >&2
    return 1
}
sql() {
    docker exec --user postgres -e PGPASSWORD "$db" psql -XAtq -v ON_ERROR_STOP=1 -U cortex -h 127.0.0.1 -c "$1"
}
docker run --rm --network none --pull never --user 0 --entrypoint sh "$candidate" -ec '
    test ! -e /usr/local/bin/gosu
    test ! -e /etc/ssl/private/ssl-cert-snakeoil.key
    test ! -e /etc/ssl/certs/ssl-cert-snakeoil.pem
    test -x /usr/bin/setpriv'
start_db "$previous"
sql "CREATE TABLE fixture (name text PRIMARY KEY); INSERT INTO fixture VALUES ('Élodie'), ('Aaron'), ('Zoë');"
query="SELECT datcollate, datctype, datlocprovider, (SELECT string_agg(name, ',' ORDER BY name) FROM fixture) FROM pg_database WHERE datname=current_database()"
expected=$(sql "$query")
echo "Debian fixture $expected"
stop_db
start_db "$candidate"
test "$(sql "$query")" = "$expected"
docker exec --user postgres "$db" sh -ec '
    umask 077
    openssl req -new -x509 -nodes -days 1 -subj /CN=localhost -addext subjectAltName=DNS:localhost \
        -keyout "$PGDATA/server.key" -out "$PGDATA/server.crt" >/dev/null 2>&1
    echo "ssl = on" >> "$PGDATA/postgresql.conf"'
stop_db
for image in "$candidate" "$previous"; do
    start_db "$image"
    test "$(sql "$query")" = "$expected"
    test "$(docker exec --user postgres -e PGPASSWORD -e PGSSLMODE=verify-full "$db" sh -ec '
        export PGSSLROOTCERT="$PGDATA/server.crt"
        psql -XAtq -h localhost -U cortex -c "SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()"')" = t
    echo "Existing Debian volume and verified TLS passed"
    stop_db
done

# Exercise fresh initialization with the default user and explicit root bootstrap.
for user in postgres 0; do
    docker volume rm "$volume" >/dev/null
    volume=$(docker volume create)
    start_db "$candidate" --user "$user"
    test "$(sql "SELECT current_setting('server_version_num')::int / 10000")" = 16
    test "$(sql 'SHOW ssl')" = off
    echo "Fresh PG16 startup passed (initial user $user)"
    stop_db
done
