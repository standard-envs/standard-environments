# The Cloud Run job an in-app plugin runs in: this commit's control-plane image as root,
# since `sandbox do --allow-egress` needs root; the agent itself runs only in the sandbox.
ARG BASE
FROM ${BASE}

ARG GE_SOURCE_COMMIT
LABEL org.opencontainers.image.title="ge-plugin-run" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 0:0
# Conversations use a tested protocol version; one-shot plugins retain the base CLIs.
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    python -m ge_core.pinned_clis --conversations install --dest /opt/ge/conversation-clis --cache /var/cache/ge-clis \
    && python -m ge_core.pinned_clis --conversations check --bindir /opt/ge/conversation-clis --home-base /opt/ge/clis/check-homes \
    && rm -rf /opt/ge/clis/check-homes
ENTRYPOINT ["python", "-m", "ge_core.plugin_exec"]
