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
isolated_compose exec -T -e CORTEX_TEST_ADMIN_PASS -e CORTEX_TEST_ISOLATED=1 -e CORTEX_TEST_REQUEST_DELAY=0.06 gateway \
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

## Offline chat and embedding regression tests

The default validation project has no engines. To test inference, use a
separate disposable gateway with four pre-staged servers and a fresh database.
Use only local model files. Install the engine binaries, Python dependencies,
Playwright and Chromium before disconnecting. Block external networking at
the OS or container level for an air-gap test. Offline application flags alone
do not enforce network isolation.

The following settings assume the servers and gateway share a loopback
interface. Inside containers, use service addresses on a private network
instead. Keep all four model aliases unique. Accept the same temporary
internal API key on the engines and gateway. Start one process per model
and wait for each to be ready before starting the next.

| Local server | Alias | Example settings |
| --- | --- | --- |
| llama.cpp Qwen3 0.6B Q8_0 | llama-chat | `-a llama-chat -c 4096 -np 1 -ngl 0 --jinja --chat-template-kwargs '{"enable_thinking":false}' --port 28101` |
| llama.cpp Nomic Embed Text v1.5 Q8_0 | llama-embed | `-a llama-embed -c 2048 -b 2048 -ub 2048 -np 1 -ngl 0 --embedding --pooling mean --port 28102` |
| vLLM Qwen3 1.7B | vllm-chat | `--served-model-name vllm-chat --max-model-len 4096 --max-num-seqs 2 --gpu-memory-utilization 0.60 --enforce-eager --default-chat-template-kwargs '{"enable_thinking":false}' --port 28103` |
| vLLM BGE small English v1.5 | vllm-embed | `--served-model-name vllm-embed --runner pooling --convert embed --max-model-len 512 --max-num-seqs 4 --gpu-memory-utilization 0.20 --enforce-eager --port 28104` |

These examples used llama.cpp b13132 on CPU and vLLM 0.35.0 on a 12 GB
GPU. Check flags against the actual engine version. The image pins for
managed deployments are separate. For each native server, supply
`llama-server -m <local-gguf>` or `vllm serve <local-directory>`, the settings
above and `--host 127.0.0.1`. Set the offline flags before starting any server.
Configure the following pool addresses in the gateway process. The shared
embedding pool recognizes llama.cpp by its advertised model owner.

```bash
export HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 VLLM_NO_USAGE_STATS=1
export OFFLINE_MODE=true REQUIRE_IMAGE_PRECACHE=true
export LLAMACPP_GEN_URLS=http://127.0.0.1:28101
export VLLM_GEN_URLS=http://127.0.0.1:28103
export VLLM_EMB_URLS=http://127.0.0.1:28102,http://127.0.0.1:28104
```

For browser checks, serve the production UI with its runtime gateway URL set
to the test gateway. Allow that UI origin in the gateway's CORS settings.
From the repository root, in an environment with the backend requirements,
`playwright` and Chromium installed, run the following commands. Set
`CORTEX_TEST_CHROMIUM` only to override the installed Chromium executable.

```bash
export CORTEX_TEST_ISOLATED=1
export CORTEX_TEST_ADMIN_PASS="${ADMIN_BOOTSTRAP_PASSWORD:?use disposable credentials}"
export CORTEX_GATEWAY_URL=http://127.0.0.1:28084
export CORTEX_TEST_UI_URL=http://127.0.0.1:23001
export CORTEX_TEST_LLAMACPP_CHAT=llama-chat CORTEX_TEST_LLAMACPP_EMBED=llama-embed
export CORTEX_TEST_VLLM_CHAT=vllm-chat CORTEX_TEST_VLLM_EMBED=vllm-embed
cd backend
python -m pytest -q -rs src/tests/test_offline_endpoints.py src/tests/test_browser_workflows.py
```

A complete run has ten API checks and thirteen browser checks with no skips.
The API tests use disposable keys and conversations. The browser tests visit
ten pages, verify saved replies from each engine and truncate one stream
before retrying against the real model. For a manual recovery check, select
a chat model, stop its server, wait for the input to disable and confirm the
other model remains selectable. Restart the same server and verify the input
recovers without reloading the page.

The admin integration suite also writes synthetic usage directly into the
disposable database. When running outside the gateway container, supply its
test database settings and set `CORTEX_TEST_ISOLATED_DB_PORT` to the exact
published loopback port. Never point these tests at an existing installation.
The endpoint checks do not cover the managed Docker lifecycle. Run the
separate `test_live_model_matrix.py` suite only on a dedicated deployment
with the documented model files, cached images and Docker control.
