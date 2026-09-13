# Public inference-only facade for the private LiteLLM management service.
# The base is mirrored into Artifact Registry and pinned by digest.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG GE_GATEWAY_RUNTIME_WHEEL
ARG GE_CLOUD_RUN_IDENTITY_WHEEL
ARG GE_SOURCE_COMMIT

COPY stage /stage
RUN set -eux; \
    pip install --no-cache-dir --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps \
      "/stage/${GE_CLOUD_RUN_IDENTITY_WHEEL}" \
      "/stage/${GE_GATEWAY_RUNTIME_WHEEL}"; \
    rm -rf /stage; \
    python -c "import ge_gateway_runtime.main; print('gateway runtime import ok')"

LABEL org.opencontainers.image.title="ge-gateway-runtime" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 65532:65532
ENTRYPOINT ["ge-gateway-runtime"]
