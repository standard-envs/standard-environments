# The production LiteLLM proxy: the mirrored upstream image with FastAPI replaced by
# the version `infra/litellm/uv.lock` locks (GHSA-f56c-v883-vx8r, STA-382).
FROM ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff AS uv

# The base is mirrored into Artifact Registry and pinned by digest; `check_overlay.py`
# fails the build unless its litellm is the pin and its FastAPI is older than the lock's.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/litellm-database@sha256:ff314575cdd283ad8385b383c69036ca498cd569a5c3e5c30c29f3fdfb46dee7

ARG LITELLM_VERSION
ARG FASTAPI_VERSION
ARG GE_SOURCE_COMMIT

# The mounts leave only empty placeholders under /tmp; ENTRYPOINT, CMD and USER stay upstream's.
RUN --mount=type=bind,source=stage,target=/tmp/ge-stage \
    --mount=type=bind,from=uv,source=/uv,target=/tmp/ge-uv \
    set -eux; \
    /app/.venv/bin/python /tmp/ge-stage/check_overlay.py before; \
    /tmp/ge-uv pip install --no-cache --python /app/.venv/bin/python --no-deps \
      --only-binary :all: --require-hashes --link-mode copy \
      --requirement /tmp/ge-stage/requirements.txt; \
    /app/.venv/bin/python /tmp/ge-stage/check_overlay.py after

LABEL org.opencontainers.image.title="ge-litellm-proxy" \
      ge.source_commit="${GE_SOURCE_COMMIT}"
