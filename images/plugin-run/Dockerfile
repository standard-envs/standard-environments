# The Cloud Run job an in-app plugin runs in: this commit's control-plane image as root,
# since `sandbox do --allow-egress` needs root; the agent itself runs only in the sandbox.
ARG BASE
FROM ${BASE}

ARG GE_SOURCE_COMMIT
LABEL org.opencontainers.image.title="ge-plugin-run" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 0:0
# Alert triage clones and pushes with git and reaches GitHub through its MCP server.
ARG GITHUB_MCP_VERSION=2.0.3
ARG GITHUB_MCP_SHA256=f797c20fe02a755865d0e2d46184ab47e31bf1619b0855b8d89c531e45a651c2
RUN set -eux; \
    apt-get update; \
    apt-get install --no-install-recommends -y git; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL --retry 8 -o /tmp/mcp.tar.gz "https://github.com/github/github-mcp-server/releases/download/v${GITHUB_MCP_VERSION}/github-mcp-server_Linux_x86_64.tar.gz"; \
    echo "${GITHUB_MCP_SHA256}  /tmp/mcp.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/mcp.tar.gz -C /usr/local/bin github-mcp-server; \
    rm -f /tmp/mcp.tar.gz; \
    git --version
# Every pinned CLI with run instructions, so a one-shot plugin's CLI need not be baked.
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    cli_dir=$(python -c 'from ge_core.pinned_clis import CONVERSATION_CLI_DIR; print(CONVERSATION_CLI_DIR)') \
    && python -m ge_core.pinned_clis --plugins install --dest "$cli_dir" --cache /var/cache/ge-clis \
    && python -m ge_core.pinned_clis --plugins check --bindir "$cli_dir" --home-base /opt/ge/clis/check-homes \
    && rm -rf /opt/ge/clis/check-homes
ENTRYPOINT ["python", "-m", "ge_core.plugin_exec"]
