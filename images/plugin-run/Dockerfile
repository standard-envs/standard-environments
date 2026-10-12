# The Cloud Run job an in-app plugin runs in: this commit's control-plane image as root,
# since `sandbox do --allow-egress` needs root; the agent itself runs only in the sandbox.
ARG BASE
FROM ${BASE}

ARG GE_SOURCE_COMMIT
LABEL org.opencontainers.image.title="ge-plugin-run" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 0:0
ENTRYPOINT ["python", "-m", "ge_core.plugin_exec"]
