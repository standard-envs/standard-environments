# The hosted VM's control plane: API, worker and orchestrator, which open Cloud SQL
# in-process. Built by scripts/build_hosted_image.py; the base is mirrored into Artifact Registry.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG GE_SOURCE_COMMIT

RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates curl openssh-client \
    && rm -rf /var/lib/apt/lists/*

# The runtime uid needs a passwd entry: OpenSSH refuses a uid without one and Harbor
# expands `~` on import, so the EC2 lane's ssh and Harbor both need /home/ge.
RUN groupadd --gid 65532 ge \
    && useradd --uid 65532 --gid 65532 --home-dir /home/ge --create-home \
        --shell /usr/sbin/nologin ge

# Each listing CLI's newest release at build time (ge_core/baked_clis.py), digest- and
# version-checked, root-owned; the layer is reused until baked_clis.toml changes.
COPY clis/packages/ge-core/src/ge_core/pinned_clis.py clis/packages/ge-core/src/ge_core/pinned_clis.toml clis/baked_clis.toml /opt/ge/clis/
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    set -eux; \
    python /opt/ge/clis/pinned_clis.py --rows /opt/ge/clis/baked_clis.toml install --dest /usr/local/bin --cache /var/cache/ge-clis; \
    python /opt/ge/clis/pinned_clis.py --rows /opt/ge/clis/baked_clis.toml check --bindir /usr/local/bin --home-base /opt/ge/clis/check-homes; \
    rm -rf /opt/ge/clis/check-homes

COPY stage /stage
RUN set -eux; \
    pip install --no-cache-dir --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps /stage/*.whl; \
    install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json; \
    rm -rf /stage; \
    python -c "import ge_api.main, ge_worker.main, ge_orchestrator.main; print('control plane import ok')"

COPY runner-code /opt/ge/runner-code
ENV GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code
ENV GE_RUNNER_METADATA=/opt/ge/runner-code/runner-contract.json

COPY app /app
WORKDIR /app
# temporal-dev.sh fetches and verifies its pinned CLI; doing it here bakes it in.
RUN set -eux; \
    scripts/temporal-dev.sh --version; \
    chown -R 65532:65532 /app/.ge-data

LABEL org.opencontainers.image.title="ge-control-plane" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 65532:65532
