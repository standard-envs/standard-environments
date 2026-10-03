# Build once from a trusted release; configure its published digest on the signer.
FROM ghcr.io/astral-sh/uv:0.11.32@sha256:df4cae8f3a96d175e2e5f992e597550000edbe78fdc2594d5cd8de1a217f504c AS uv
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00
COPY --from=uv /uv /usr/local/bin/uv
# This apt step runs only in the operator-reviewed toolchain build, never selected source.
# Managed steps use its configured immutable digest; rebuilds require review and repinning.
# The publisher never builds this Dockerfile or supplies it signing/cloud credentials.
RUN apt-get update && apt-get install --no-install-recommends -y ca-certificates curl git \
    && rm -rf /var/lib/apt/lists/*
COPY infra/runner-builder/bootstrap_registry_auth.py /opt/ge/bootstrap_registry_auth.py
COPY images/batch-runner/build-backends /opt/ge/build-backends
RUN set -eu; \
    for lock in /opt/ge/build-backends/*.txt; do \
      python -m pip download --no-deps --require-hashes --only-binary=:all: \
        --dest /opt/ge/build-backend-wheels --requirement "$lock"; \
    done
COPY images/batch-runner/Dockerfile /opt/ge/runner-toolchain-pins
RUN set -eu; \
    eval "$(sed -n 's/^ARG \(DOCKER_CLI_.*\|BUILDX_.*\)=/\1=/p' /opt/ge/runner-toolchain-pins)"; \
    curl -fsSL -o /var/tmp/docker.tgz "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz"; \
    echo "${DOCKER_CLI_SHA256}  /var/tmp/docker.tgz" | sha256sum -c -; \
    tar -xzf /var/tmp/docker.tgz -C /var/tmp docker/docker; \
    install -m 0755 /var/tmp/docker/docker /usr/local/bin/docker; \
    mkdir -p /usr/local/lib/docker/cli-plugins; \
    curl -fsSL -o /usr/local/lib/docker/cli-plugins/docker-buildx "https://github.com/docker/buildx/releases/download/${BUILDX_VERSION}/buildx-${BUILDX_VERSION}.linux-amd64"; \
    echo "${BUILDX_SHA256}  /usr/local/lib/docker/cli-plugins/docker-buildx" | sha256sum -c -; \
    chmod 0755 /usr/local/lib/docker/cli-plugins/docker-buildx; \
    rm -rf /var/tmp/docker /var/tmp/docker.tgz; \
    uv --version; git --version; docker --version; docker buildx version
