# The batch runner image (ticket 121): what the Batch VM's container runs.
#
# It carries only the toolchain: the exactly pinned Harbor fork, ge-core's locked
# dependencies, a Docker CLI with the Compose and Buildx plugins, and the
# bootstrap. ge-core itself arrives per job: the bootstrap installs the launching
# worker's wheels from the lane's CAS, so a code change never needs a new image.
# The VM's daemon is reached over the mounted socket, so Harbor's docker provider
# runs on the VM exactly as it does on a worker. Nothing here resolves the private
# fork: the build script stages wheels and a locked requirements file
# (`scripts/build_batch_runner_image.py`).

# Base comes from our own registry, published from the beast build host; Docker
# Hub is never contacted (principal ruling, 2026-09-03).
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00 AS toolchain

ARG DOCKER_CLI_VERSION=29.7.2
ARG DOCKER_CLI_SHA256=803d433f226db4776e1768fd319fc6c6e4935a456acf84fcc0080818b854bc8f
ARG COMPOSE_VERSION=v5.5.0
ARG COMPOSE_SHA256=c57ab918abd5b05ca7e7d0f275875dd1330a695074f309dc9eab1b49efafcd4b
ARG BUILDX_VERSION=v0.36.1
ARG BUILDX_SHA256=48af8a397ebd60178778bf63611dbcebe5f5e7a9be90eb9147b24b9587455778
ARG DENO_VERSION=v2.9.5
ARG DENO_SHA256=8b010a3b1a4a0188a67cdb8a7a27348b2a501af78aec7fc74f2ace167368d530
ARG HARBOR_WHEEL
ARG REWARDKIT_WHEEL
ARG HARBOR_COMMIT
ARG BESPOKELABS_SANDBOX_COMMIT
ARG MULTI_AGENT_HARNESS_COMMIT
ARG GE_REQUIREMENTS
ARG GE_RECIPE
ARG GE_BOOTSTRAP
ARG GE_SOURCE_COMMIT
ARG GE_SOURCE_BRANCH
ARG GE_BUILT_AT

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

COPY .ge-data/batch-runner-stage/toolchain /stage
# `--no-deps`: the export is complete, and pip would put back orjson, which the lock leaves out.
RUN set -eux; \
    pip install --no-cache-dir --no-deps --require-hashes --only-binary=:all: --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps \
      "/stage/${HARBOR_WHEEL}" "/stage/${REWARDKIT_WHEEL}"; \
    install -D -m 0644 /stage/runner_bootstrap.py /opt/ge/runner_bootstrap.py; \
    install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json; \
    cp -a /stage/bespokelabs-sandbox /opt/ge/bespokelabs-sandbox; \
    cp -a /stage/multi-agent-harness /opt/ge/multi-agent-harness; \
    python -c "import sysconfig; from pathlib import Path; (Path(sysconfig.get_path('purelib')) / 'ge-team-toolchain.pth').write_text('/opt/ge/bespokelabs-sandbox/src\n/opt/ge/multi-agent-harness/src\n')"; \
    grep -q "sha256:$(sha256sum "/stage/${HARBOR_WHEEL}" | cut -d' ' -f1)" /opt/ge/harbor-wheels.json; \
    rm -rf /stage; \
    harbor --version; \
    python -c "import harbor, google.cloud.storage, docker, bespokelabs.sandbox, bespokelabs.sandbox.backends.docker, multi_agent_harness.harbor.environment, multi_agent_harness.harbor.agent; print('toolchain ok')"

# Review notes (PR 3677, OCR 4833170075 & 4833525970): this LABEL block
# (including org.opencontainers.image.title="ge-batch-runner") predates PR #3677
# on the shared toolchain stage, and provenance labels stay here by contract
# (test_build_batch_runner_image_script.py:test_the_dockerfile_runner_targets_start_the_bootstrap).
LABEL org.opencontainers.image.title="ge-batch-runner" \
      ge.harbor.commit="${HARBOR_COMMIT}" \
      ge.bespokelabs_sandbox.commit="${BESPOKELABS_SANDBOX_COMMIT}" \
      ge.multi_agent_harness.commit="${MULTI_AGENT_HARNESS_COMMIT}" \
      ge.requirements="${GE_REQUIREMENTS}" \
      ge.bootstrap="${GE_BOOTSTRAP}" \
      ge.recipe="${GE_RECIPE}" \
      ge.source_commit="${GE_SOURCE_COMMIT}" \
      ge.source_branch="${GE_SOURCE_BRANCH}" \
      ge.built_at="${GE_BUILT_AT}"

RUN mkdir -p /work
WORKDIR /work

FROM toolchain AS gcpbatch
ARG HUB_UV_VERSION=0.11.28
ARG HUB_UV_SHA256=e490a6464492183c5d4534a5527fb4440f7f2bb2f228162ad7e4afe076dc0224
# Bake multi-agent-harness's hub runtime (uv, Python 3.12, hub-constraints venv)
# only in gcpbatch so catalogsync does not inherit the unused ~66 MiB archive.
RUN set -eux; \
    BUILD_DIR=/var/cache/ge-hub-build; \
    mkdir -p "${BUILD_DIR}/uv-extract" "${BUILD_DIR}/uv-cache" /opt/multi-agent-harness/bin; \
    curl -fsSL -o "${BUILD_DIR}/uv.tgz" \
      "https://github.com/astral-sh/uv/releases/download/${HUB_UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"; \
    echo "${HUB_UV_SHA256}  ${BUILD_DIR}/uv.tgz" | sha256sum -c -; \
    tar -xzf "${BUILD_DIR}/uv.tgz" -C "${BUILD_DIR}/uv-extract"; \
    install -m 0755 "${BUILD_DIR}/uv-extract/uv-x86_64-unknown-linux-gnu/uv" /opt/multi-agent-harness/bin/uv; \
    export UV_PYTHON_INSTALL_DIR=/opt/multi-agent-harness/python UV_CACHE_DIR="${BUILD_DIR}/uv-cache"; \
    /opt/multi-agent-harness/bin/uv venv -q --python 3.12 --python-preference only-managed /opt/multi-agent-harness/venv; \
    HUB_WHEEL=$(python -c "from pathlib import Path; from multi_agent_harness.harbor import hubruntime; print(hubruntime.build_wheel(Path('/var/cache/ge-hub-build'), Path('/opt/ge/multi-agent-harness')))"); \
    /opt/multi-agent-harness/bin/uv pip install -q --python /opt/multi-agent-harness/venv/bin/python \
      -c /opt/ge/multi-agent-harness/src/multi_agent_harness/harbor/hub-constraints.txt \
      "multi-agent-harness[hub] @ file://${HUB_WHEEL}"; \
    tar -cf /opt/ge/hub-runtime.tar -C / opt/multi-agent-harness; \
    rm -rf "${BUILD_DIR}" /opt/multi-agent-harness
ENTRYPOINT ["python", "/opt/ge/runner_bootstrap.py", "ge_core.gcp_batch.runner"]

# A Cloud Run Job has no worker to ship its code, so this one target bakes it.
FROM toolchain AS catalogsync
ARG GE_CORE_WHEEL
# Workspace members ge-core depends on, as wheels; `-e ./...` cannot install here.
ARG GE_WORKSPACE_WHEELS=""
COPY .ge-data/batch-runner-stage/code /code
RUN set -eux; \
    pip install --no-cache-dir --no-deps "/code/${GE_CORE_WHEEL}"; \
    for wheel in ${GE_WORKSPACE_WHEELS}; do \
      pip install --no-cache-dir --no-deps "/code/${wheel}"; \
    done; \
    rm -rf /code
ENTRYPOINT ["python", "-m", "ge_core.adapters.cheaperinference_sync_cli"]
