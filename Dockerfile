FROM ghcr.io/astral-sh/uv:python3.14-bookworm

WORKDIR /usr/src/app

# app-sync: git ships with the base image; ssh fetches with the
# deploy key, nss_wrapper gives ssh a passwd entry for a uid without one, and
# tini is PID 1 so "domovoy supervise" children are reaped and signalled.
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client libnss-wrapper tini \
    && rm -rf /var/lib/apt/lists/*

RUN uv venv /opt/domovoy-venv

ENV VIRTUAL_ENV=/opt/domovoy-venv
# uv sync ignores VIRTUAL_ENV; UV_PROJECT_ENVIRONMENT is what directs it here
ENV UV_PROJECT_ENVIRONMENT=/opt/domovoy-venv
ENV PATH="/opt/domovoy-venv/bin:$PATH"
# Keep uv cache inside the build layer only; it is cleaned up below
ENV UV_CACHE_DIR=/tmp/uv-cache

# The application directories are read-only at runtime, so no bytecode cache
# can be written there; a writable HOME is provided for libraries that need one.
ENV PYTHONDONTWRITEBYTECODE=1
ENV HOME=/tmp

COPY pyproject.toml uv.lock README.md ./

COPY domovoy ./domovoy
COPY examples ./examples

# Install locked dependencies (no dev extras) and remove the build cache so it
# does not bloat the final image.  uv sync --frozen respects uv.lock exactly.
RUN uv sync --frozen --no-dev \
    && rm -rf /tmp/uv-cache

# Support running as ANY uid (docker run --user X:Y): keep the app and venv
# root-owned and world-read/executable, with no world-write anywhere. Runtime
# writes only go to /config (user-mounted), $HOME (/tmp), and the runtime-site
# directory below (sticky-writable like /tmp; mount a volume there to persist
# runtime pip installs across container recreation).
RUN chmod -R a+rX /usr/src/app /opt/domovoy-venv \
    && mkdir -p /var/lib/domovoy/runtime-site \
    && chmod 1777 /var/lib/domovoy /var/lib/domovoy/runtime-site

# Default to a non-root numeric uid with no passwd entry; any other uid works
# via --user since nothing depends on this specific identity.
USER 65532:65532

WORKDIR /config

EXPOSE 8081

# Probe that the process is alive by checking whether the web API port is
# accepting connections.  A TCP-level check works even when auth is required,
# and gracefully degrades when the web API is disabled (health check will fail,
# which is appropriate — the container is not fully operational).
HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD python -c "import socket, sys; s=socket.socket(); s.settimeout(5); s.connect(('127.0.0.1', 8081)); s.close()" 2>/dev/null || exit 1

ENTRYPOINT [ "/usr/bin/tini", "--" ]

# Deployments that follow a Git branch run
# "domovoy supervise -- domovoy run --config /config/config.yml" instead
# (see docs/source/guides/app-sync.md).
CMD [ "domovoy", "run", "--config", "/config/config.yml" ]
