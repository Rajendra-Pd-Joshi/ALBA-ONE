# syntax=docker/dockerfile:1.7
# ==============================================================================
# ALBA ONE — Hardened Multi-Stage API & Worker Dockerfile (`apps/api/Dockerfile`)
# - Multi-stage (`builder` -> `runtime` -> targets `api` and `worker`)
# - Base images pinned by digest (see `docs/RUNBOOK_DEPLOY.md` for refresh steps)
# - Numeric non-root `USER 10001:10001`, fixed `HOME=/home/alba`, `PYTHONDONTWRITEBYTECODE=1`
# - Package managers (`apt`, `dpkg`, `pip`) removed from final stage
# - Compatible with `read_only: true` root filesystem (`/tmp` mounted as tmpfs/emptyDir)
# ==============================================================================
ARG UV_BASE_IMAGE=ghcr.io/astral-sh/uv:0.13.17-python3.12-trixie-slim@sha256:c216d93068cad8a71e9f2797b56cb38c36ce1bceb7ab01ef3b02a05cf74bc20c
ARG PYTHON_RUNTIME_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${UV_BASE_IMAGE} AS builder
WORKDIR /build
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONDONTWRITEBYTECODE=1

COPY pyproject.toml uv.lock README.md /build/
COPY apps/api/pyproject.toml /build/apps/api/pyproject.toml
COPY apps/api/src /build/apps/api/src

# Optional BuildKit secret mount for private package indexes (never passed via ARG/ENV)
RUN --mount=type=secret,id=pip_index_url,required=false \
    UV_PROJECT_ENVIRONMENT=/opt/venv uv sync --frozen --no-dev --no-editable --package alba-one --no-cache

FROM ${PYTHON_RUNTIME_IMAGE} AS runtime
ARG APP_VERSION=1.0.0
ARG GIT_COMMIT=unknown

LABEL org.opencontainers.image.title="alba-one-api" \
      org.opencontainers.image.vendor="ALBACONNECT Inc." \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.source="https://github.com/Rajendra-Pd-Joshi/ALBA-ONE"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/alba \
    PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH=/app/apps/api/src:/app \
    MODEL_CONFIG_PATH=/app/config/models.yaml \
    TZ=Asia/Tokyo \
    TMPDIR=/tmp

# Create numeric non-root user 10001:10001 and remove package managers from final image
# apt-get dist-upgrade: base-image Debian packages lag security fixes (Trivy
# HIGH/CRITICAL gate); upgrade to current trixie security versions, then
# remove package managers incl. base-image pip/setuptools/wheel/ensurepip
# (unused: app runs from /opt/venv, no runtime installs).
RUN apt-get update && \
    apt-get dist-upgrade -y --no-install-recommends && \
    groupadd --gid 10001 alba && \
    useradd --uid 10001 --gid 10001 --create-home --home-dir /home/alba --shell /usr/sbin/nologin alba && \
    mkdir -p /app && \
    chown -R 10001:10001 /app /home/alba && \
    rm -rf /var/lib/apt/lists/* /usr/bin/apt* /usr/bin/dpkg* /opt/venv/bin/pip* \
      /usr/local/lib/python3.12/ensurepip \
      /usr/local/lib/python3.12/site-packages/pip \
      /usr/local/lib/python3.12/site-packages/pip-*.dist-info \
      /usr/local/lib/python3.12/site-packages/setuptools \
      /usr/local/lib/python3.12/site-packages/setuptools-*.dist-info \
      /usr/local/lib/python3.12/site-packages/wheel \
      /usr/local/lib/python3.12/site-packages/wheel-*.dist-info \
      /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.12

WORKDIR /app
COPY --from=builder --chown=10001:10001 /opt/venv /opt/venv
# PYTHONPATH points at the copied src tree (not only the venv wheel) so
# package data (mcp_servers/registry.yaml) and find_repo_root() resolution
# (config/ontology_demo.yaml under /app) work exactly as in the repo.
COPY --chown=10001:10001 apps/api/src /app/apps/api/src
COPY --chown=10001:10001 apps/api/alembic /app/apps/api/alembic
COPY --chown=10001:10001 apps/api/alembic.ini /app/apps/api/alembic.ini
COPY --chown=10001:10001 config /app/config
COPY --chown=10001:10001 i18n /app/i18n
COPY --chown=10001:10001 prompts /app/prompts
COPY --chown=10001:10001 infra/seed /app/infra/seed
COPY --chown=10001:10001 evals/reports /app/evals/reports

USER 10001:10001

FROM runtime AS api
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD ["/opt/venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=3)"]
ENTRYPOINT ["/opt/venv/bin/uvicorn", "alba_one.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-server-header"]

FROM runtime AS worker
# Real worker (Step 11): polls decision_outbox, resumes HITL checkpoints,
# touches a heartbeat file each poll. Also the one-shot init job:
#   docker run ... alba-one-worker --init-db   (migrations + optional seed)
ENV WORKER_HEARTBEAT_FILE=/tmp/alba-worker-heartbeat
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["/opt/venv/bin/python", "-c", "import os,time,pathlib,sys; p=pathlib.Path(os.getenv('WORKER_HEARTBEAT_FILE','/tmp/alba-worker-heartbeat')); sys.exit(0 if p.exists() and time.time()-p.stat().st_mtime < 90 else 1)"]
ENTRYPOINT ["/opt/venv/bin/python", "-m", "alba_one.worker"]
