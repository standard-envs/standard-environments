# The hosted VM's control plane: API, worker, orchestrator, and the Temporal dev
# server and Cloud SQL Auth Proxy they reach on loopback. Built by
# scripts/build_hosted_image.py; the base is mirrored into Artifact Registry.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG CLOUD_SQL_PROXY_VERSION=2.25.0
# Hashed from Google's release bucket over HTTPS; none is published beside it.
ARG CLOUD_SQL_PROXY_SHA256=091a9a12eddab6c028b6c563a4f2dacd067e8f7689c25a3fb4afce397e1f0c60
ARG GE_SOURCE_COMMIT

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL --proto '=https' -o /usr/local/bin/cloud-sql-proxy \
      "https://storage.googleapis.com/cloud-sql-connectors/cloud-sql-proxy/v${CLOUD_SQL_PROXY_VERSION}/cloud-sql-proxy.linux.amd64"; \
    echo "${CLOUD_SQL_PROXY_SHA256}  /usr/local/bin/cloud-sql-proxy" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/cloud-sql-proxy; \
    cloud-sql-proxy --version

# The pinned vendor CLIs the API's model lists run (ge_core/pinned_clis.toml), in
# their own layer so it caches until a row changes; root-owned, so never self-updated.
COPY clis/packages/ge-core/src/ge_core/pinned_clis.py clis/packages/ge-core/src/ge_core/pinned_clis.toml /opt/ge/clis/
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    set -eux; \
    python /opt/ge/clis/pinned_clis.py install --dest /usr/local/bin --cache /var/cache/ge-clis; \
    python /opt/ge/clis/pinned_clis.py check --bindir /usr/local/bin --home-base /opt/ge/clis/check-homes; \
    rm -rf /opt/ge/clis/check-homes

COPY stage /stage
RUN set -eux; \
    pip install --no-cache-dir --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps /stage/*.whl; \
    rm -rf /stage; \
    python -c "import ge_api.main, ge_worker.main, ge_orchestrator.main; print('control plane import ok')"

COPY runner-code /opt/ge/runner-code
ENV GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code

COPY app /app
WORKDIR /app
# temporal-dev.sh fetches and verifies its pinned CLI; doing it here bakes it in.
RUN set -eux; \
    scripts/temporal-dev.sh --version; \
    chown -R 65532:65532 /app/.ge-data

LABEL org.opencontainers.image.title="ge-control-plane" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 65532:65532
