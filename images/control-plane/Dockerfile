# The hosted VM's control plane: API, worker and orchestrator, which open Cloud SQL
# in-process. Built by scripts/build_hosted_image.py; its base is the shared runtime.
ARG BASE
FROM golang:1.27.4-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS tailnet
WORKDIR /build
COPY app/services/api/scripts/tailnet/ ./
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /ge-tailnet .

FROM ${BASE}

ARG GE_CONTENT_VERSION
USER 0:0

# Each listing CLI's newest release at build time (ge_core/baked_clis.py), digest- and
# version-checked, root-owned; the layer is reused until baked_clis.toml changes.
COPY clis/packages/ge-core/src/ge_core/pinned_clis.py clis/packages/ge-core/src/ge_core/pinned_clis.toml clis/baked_clis.toml /opt/ge/clis/
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    set -eux; \
    python /opt/ge/clis/pinned_clis.py --rows /opt/ge/clis/baked_clis.toml install --dest /usr/local/bin --cache /var/cache/ge-clis; \
    python /opt/ge/clis/pinned_clis.py --rows /opt/ge/clis/baked_clis.toml check --bindir /usr/local/bin --home-base /opt/ge/clis/check-homes; \
    rm -rf /opt/ge/clis/check-homes

COPY stage /stage
# `--no-deps`: the export is complete, and pip would put back orjson, which the lock leaves out.
RUN set -eux; \
    pip install --no-cache-dir --no-deps --require-hashes --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps /stage/*.whl; \
    rm -rf /stage; \
    python -c "import ge_api.main, ge_worker.main, ge_orchestrator.main; print('control plane import ok')"

# The private team-harness wheel turns team runs on (ADR-0095): listed for the batch VMs,
# and installed because the worker's Harbor imports it here for a local Docker team
# (review finding shown invalid: it is not unused). An unpaired build's team/ is empty.
COPY team /team
RUN set -eux; \
    find /team -name '*.whl' -exec pip install --no-cache-dir --no-deps {} +; \
    python -c "from pathlib import Path; from ge_core.runner_code import add_wheels; add_wheels(Path('/team'), Path('/opt/ge/runner-code'))"; \
    rm -rf /team

COPY --from=tailnet /ge-tailnet /usr/local/bin/ge-tailnet
# Keep private CLI uploads on Docker's separate in-memory volume.
ENV GE_CLI_PROXY_SPOOL=/dev/shm

COPY app /app
WORKDIR /app
# temporal-dev.sh fetches and verifies its pinned CLI; doing it here bakes it in.
RUN set -eux; \
    scripts/temporal-dev.sh --version; \
    chown -R 65532:65532 /app/.ge-data

ARG GE_HOSTED_PROFILE=
ENV GE_HOSTED_PROFILE=${GE_HOSTED_PROFILE}
# Hosted builds expose /app/ge_hosted via site-packages .pth and verify entrypoints.
RUN set -eux; \
    if [ -n "${GE_HOSTED_PROFILE}" ]; then \
      python -c 'import pathlib, sysconfig; (pathlib.Path(sysconfig.get_path("purelib")) / "ge_hosted_app.pth").write_text("/app\n")'; \
      python -c "import ge_hosted.api, ge_hosted.billing_job, ge_hosted.cli, ge_hosted.serve, ge_hosted.worker; print('hosted import ok')"; \
    fi

LABEL org.opencontainers.image.title="ge-control-plane" \
      ge.content_version="${GE_CONTENT_VERSION}"

USER 65532:65532
