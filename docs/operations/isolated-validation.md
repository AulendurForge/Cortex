# Isolated five-service validation

Use a clean, trusted checkout on an x86-64 Docker host with Compose. This standalone
file starts the production UI and gateway images with new PostgreSQL, Redis and
Prometheus storage. Only the UI and gateway publish ports, both on loopback.
There is no Docker socket, host networking, GPU, external inference or host model
storage. The monitoring configuration scrapes only the gateway and its discovery
endpoint. Use disposable credentials and synthetic test data. This setup checks
fresh initialization. It cannot verify production volume upgrades, TLS termination,
actual engine startup, transfer drives or bundle import and export.

Use a fresh Alpine PostgreSQL data directory with ICU `en-US`. Alpine's default
sorting of accented organization names differs from Debian's `en_US.utf8`.
ICU matched Debian in an eight-name rehearsal. Test application-specific sorting
and indexes before any migration. Keep existing production volumes on Debian.
Changing initialization arguments cannot update an existing cluster.

Check the [Prometheus build prerequisites](production-deployment.md#prometheus-build).
Run these commands from the repository root in a fresh Bash shell. Keep the same
shell for teardown so the project identifier and credentials remain available.

```bash
set -euo pipefail
export CORTEX_VERSION="validation-$(git rev-parse --short=12 HEAD)-$(openssl rand -hex 4)"
export POSTGRES_PASSWORD="$(openssl rand -hex 32)"
export INTERNAL_VLLM_API_KEY="$(openssl rand -hex 32)"
export SESSION_SECRET="$(openssl rand -hex 32)"
export ADMIN_BOOTSTRAP_PASSWORD="$(openssl rand -hex 32)"
unset POSTGRES_IMAGE REDIS_IMAGE PROMETHEUS_IMAGE COMPOSE_PROFILES
isolated_compose() {
  docker compose --env-file /dev/null -p "$CORTEX_VERSION" -f docker.compose.isolated.yaml "$@"
}
docker build -f infra/Dockerfile.postgres -t "postgres:$CORTEX_VERSION" infra
docker build -f infra/Dockerfile.redis -t "redis:$CORTEX_VERSION" infra
docker build -t "cortex-gateway:$CORTEX_VERSION" backend
docker build --target prod -t "cortex-frontend:$CORTEX_VERSION" frontend
bash scripts/build-prometheus.sh "prom/prometheus:$CORTEX_VERSION"
isolated_compose up -d --no-build --pull never --wait --wait-timeout 120
curl -fsS http://127.0.0.1:23001/login >/dev/null
curl -fsS http://127.0.0.1:28084/health
isolated_compose exec -T redis redis-cli ping
isolated_compose exec -T postgres psql -U cortex -Atc 'SELECT 1'
# Expected order is a-10,alpha,Alpha,Beta,Éclair,Örebro,Zeta,π
isolated_compose exec -T postgres psql -U cortex -Atc \
  "SELECT string_agg(n, ',' ORDER BY n) FROM unnest(ARRAY['Éclair','Alpha','alpha','Örebro','Zeta','π','Beta','a-10']) n"
isolated_compose exec -T prometheus wget -qO- http://127.0.0.1:9090/-/ready
isolated_compose exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
export CORTEX_TEST_ADMIN_PASS="$ADMIN_BOOTSTRAP_PASSWORD"
isolated_compose exec -T -e CORTEX_TEST_ADMIN_PASS -e CORTEX_TEST_REQUEST_DELAY=0.06 gateway \
  python -m pytest src/tests -m "not live" --ignore=src/tests/test_bundles_integration.py \
  --deselect=src/tests/test_model_crud_api.py::test_start_without_files_fails_cleanly_then_stop
```

The excluded tests require Docker control or GPU inference. To exercise schema
parity as well, copy the checkout's `frontend/src/lib/validators.ts` to the
gateway's temporary filesystem and set `CORTEX_FRONTEND_VALIDATORS` to its path.
Run `npm ci`, `npm run typecheck`, `npm run lint` and `npm test` in a separate
clean copy of `frontend` with Node 22. The standalone runtime omits build tools.

After collecting evidence, remove only this disposable project and its volumes.

```bash
isolated_compose down --volumes
unset POSTGRES_PASSWORD INTERNAL_VLLM_API_KEY SESSION_SECRET ADMIN_BOOTSTRAP_PASSWORD CORTEX_TEST_ADMIN_PASS
```
