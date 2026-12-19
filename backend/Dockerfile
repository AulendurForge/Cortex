# Cortex gateway image.
#
# Runs as the non-root `cortex` user. For host-integrated Compose only, the entrypoint (started as root) adds the GID that owns
# /var/run/docker.sock as a supplementary group and then drops privileges with setpriv, so
# the gateway can talk to the Docker daemon on any host without knowing the docker GID at
# build time. Set CORTEX_RUN_AS_ROOT=true to skip the privilege drop (debugging only).
#
# Host directories mounted rw (/var/cortex/exports, /var/cortex/models for multipart GGUF
# handling) must be writable by CORTEX_UID (default 1000):  sudo chown -R 1000 /var/cortex/exports
#
# Stages:  deps  = base OS packages + Python requirements (no source). `make build-deps` tags it as
#                  cortex-gateway-deps:<version>; a transfer bundle ships it so the gateway can be
#                  rebuilt on an air-gapped host from source with Dockerfile.offline (no pip, no apk).
#          final = deps + source (the default target)
ARG PYTHON_IMAGE=python:3.11.18-alpine3.25
FROM ${PYTHON_IMAGE} AS deps

ARG CORTEX_UID=1000
ARG CORTEX_GID=1000

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# iproute2: host-IP detection in the entrypoint; curl: compose healthcheck; util-linux: setpriv
RUN apk upgrade --no-cache \
    && apk add --no-cache bash curl iproute2 setpriv grep coreutils \
    && addgroup -g "${CORTEX_GID}" cortex \
    && adduser -D -u "${CORTEX_UID}" -G cortex -s /bin/bash cortex \
    && setpriv --version

# Optional wheelhouse for air-gapped builds: `pip download -r requirements.txt -d wheels/`
# on a connected host, then `docker build --build-arg PIP_FIND_LINKS=/wheels ...`.
COPY requirements.txt .
# `wheel[s]/` is a glob so the COPY succeeds when no wheelhouse is present
COPY requirements.txt wheel[s]/ /wheels/
ARG PIP_FIND_LINKS=""
RUN if [ -n "${PIP_FIND_LINKS}" ]; then \
        pip install --no-cache-dir --no-index --find-links "${PIP_FIND_LINKS}" -r requirements.txt; \
    else \
        pip install --no-cache-dir -r requirements.txt; \
    fi \
    && rm -rf /wheels

FROM deps AS final
# Check the resolved dependencies, then leave the installer and its vendored tools in deps.
RUN python -m pip check && python -m pip uninstall -y pip
COPY src ./src
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini
COPY pytest.ini conftest.py ./
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh && install -d -o cortex -g cortex /var/cortex /var/cortex/models /var/cortex/exports /var/cortex/hf-cache
USER cortex

EXPOSE 8084
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8084/health || exit 1

ENTRYPOINT ["./entrypoint.sh"]
