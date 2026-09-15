# The GCP Batch runner image (ticket 121): what the Batch VM's container runs.
#
# It carries ge-core, the exactly pinned Harbor fork, and a Docker CLI with
# the Compose and Buildx plugins; the VM's daemon is reached over the mounted socket, so
# Harbor's docker provider runs on the VM exactly as it does on a worker.
# Nothing here resolves the private fork: the build script stages wheels and
# a locked requirements file (`scripts/build_batch_runner_image.py`).

# Base comes from our own registry, published from the beast build host; Docker
# Hub is never contacted (principal ruling, 2026-09-03).
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00 AS runtime

ARG DOCKER_CLI_VERSION=29.7.2
ARG DOCKER_CLI_SHA256=803d433f226db4776e1768fd319fc6c6e4935a456acf84fcc0080818b854bc8f
ARG COMPOSE_VERSION=v5.5.0
ARG COMPOSE_SHA256=c57ab918abd5b05ca7e7d0f275875dd1330a695074f309dc9eab1b49efafcd4b
ARG BUILDX_VERSION=v0.36.1
ARG BUILDX_SHA256=48af8a397ebd60178778bf63611dbcebe5f5e7a9be90eb9147b24b9587455778
ARG DENO_VERSION=v2.9.5
ARG DENO_SHA256=8b010a3b1a4a0188a67cdb8a7a27348b2a501af78aec7fc74f2ace167368d530
ARG GE_CORE_WHEEL
# Workspace members ge-core depends on, as wheels; `-e ./...` cannot install here.
ARG GE_WORKSPACE_WHEELS=""
ARG HARBOR_WHEEL
ARG REWARDKIT_WHEEL
ARG HARBOR_COMMIT
ARG GE_MANIFEST_SCHEMA
ARG GE_CORE_VERSION
ARG GE_SOURCE_COMMIT
ARG GE_SOURCE_BRANCH
ARG GE_BUILT_AT
ARG GE_RUNNER_CONTRACT

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl git unzip \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL -o /tmp/docker.tgz \
      "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz"; \
    echo "${DOCKER_CLI_SHA256}  /tmp/docker.tgz" | sha256sum -c -; \
    tar -xzf /tmp/docker.tgz -C /tmp docker/docker; \
    install -m 0755 /tmp/docker/docker /usr/local/bin/docker; \
    rm -rf /tmp/docker /tmp/docker.tgz; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-compose \
      "https://github.com/docker/compose/releases/download/${COMPOSE_VERSION}/docker-compose-linux-x86_64"; \
    echo "${COMPOSE_SHA256}  /usr/local/lib/docker/cli-plugins/docker-compose" | sha256sum -c -; \
    chmod 0755 /usr/local/lib/docker/cli-plugins/docker-compose; \
    curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
      "https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-amd64"; \
    echo "${BUILDX_SHA256}  /usr/local/lib/docker/cli-plugins/docker-buildx" | sha256sum -c -; \
    chmod 0755 /usr/local/lib/docker/cli-plugins/docker-buildx; \
    docker --version; docker compose version; docker buildx version

RUN set -eux; \
    curl -fsSL -o /tmp/deno.zip \
      "https://github.com/denoland/deno/releases/download/${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip"; \
    echo "${DENO_SHA256}  /tmp/deno.zip" | sha256sum -c -; \
    unzip /tmp/deno.zip -d /usr/local/bin; \
    rm /tmp/deno.zip; \
    deno --version

COPY .ge-data/batch-runner-stage /stage
RUN set -eux; \
    pip install --no-cache-dir --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps \
      "/stage/${HARBOR_WHEEL}" "/stage/${REWARDKIT_WHEEL}" "/stage/${GE_CORE_WHEEL}"; \
    for wheel in ${GE_WORKSPACE_WHEELS}; do \
      pip install --no-cache-dir --no-deps "/stage/${wheel}"; \
    done; \
    rm -rf /stage; \
    harbor --version; \
    python -c "import ge_core.gcp_batch.runner, harbor; print('runner import ok')"

LABEL org.opencontainers.image.title="ge-batch-runner" \
      ge.harbor.commit="${HARBOR_COMMIT}" \
      ge.manifest_schema="${GE_MANIFEST_SCHEMA}" \
      ge.ge_core_version="${GE_CORE_VERSION}" \
      ge.source_commit="${GE_SOURCE_COMMIT}" \
      ge.source_branch="${GE_SOURCE_BRANCH}" \
      ge.built_at="${GE_BUILT_AT}" \
      ge.runner_contract="${GE_RUNNER_CONTRACT}"

RUN mkdir -p /work
WORKDIR /work
ENTRYPOINT ["python", "-m", "ge_core.gcp_batch.runner"]

FROM runtime AS awsbatch
ENTRYPOINT ["python", "-m", "ge_core.aws_batch.runner"]

FROM runtime AS gcpbatch

FROM runtime AS catalogsync
ENTRYPOINT ["python", "-m", "ge_core.adapters.cheaperinference_sync_cli"]
