# The Cloud Run job an in-app plugin runs in: this commit's shared runtime image as root,
# since `sandbox do --allow-egress` needs root; the agent itself runs only in the sandbox.
ARG BASE

# Node is .nvmrc's release from nodejs.org, refused unless its pinned SHA256 matches
# (the web image's installer): a Batch-lane role runs the repo's pre-push gate.
FROM ${BASE} AS node
# The base ends as uid 65532, which cannot write /opt.
USER 0:0
COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

# Bun is .bun-version's release from GitHub, refused unless its pinned SHA256 matches
# (the web image's Node installer pattern): a Batch-lane role runs the repo's pre-push gate.
FROM ${BASE} AS bun
ARG TARGETARCH
USER 0:0
COPY .bun-version images/web/fetch_bun.py images/web/bun-releases.json /build/
RUN python3 /build/fetch_bun.py /build/.bun-version /build/bun-releases.json /opt/bun

FROM ${BASE}

ARG GE_CONTENT_VERSION
LABEL org.opencontainers.image.title="ge-plugin-run" \
      ge.content_version="${GE_CONTENT_VERSION}"

USER 0:0
ARG GE_APT_PACKAGES
ARG GE_APT_PLAN_SHA256
RUN --mount=type=bind,source=scripts/hosted_image_apt.sh,target=/opt/ge-apt.sh \
    /bin/sh /opt/ge-apt.sh install "$GE_APT_PLAN_SHA256" $GE_APT_PACKAGES

# Alert triage clones and pushes with git and reaches GitHub through its MCP server.
ARG GITHUB_MCP_VERSION=2.0.3
ARG GITHUB_MCP_SHA256=f797c20fe02a755865d0e2d46184ab47e31bf1619b0855b8d89c531e45a651c2
RUN set -eux; \
    curl -fsSL --retry 8 -o /opt/mcp.tar.gz "https://github.com/github/github-mcp-server/releases/download/v${GITHUB_MCP_VERSION}/github-mcp-server_Linux_x86_64.tar.gz"; \
    echo "${GITHUB_MCP_SHA256}  /opt/mcp.tar.gz" | sha256sum -c -; \
    tar -xzf /opt/mcp.tar.gz -C /usr/local/bin github-mcp-server; \
    rm -f /opt/mcp.tar.gz; \
    git --version
# On the Batch lane (`lane = "gcpbatch"`) a role runs in its own container on the VM's
# dockerd, with `gh`, Postgres, Node, pnpm and Bun for the repo's pre-push gate.
ARG DOCKER_CLI_VERSION=29.7.2
ARG DOCKER_CLI_SHA256=803d433f226db4776e1768fd319fc6c6e4935a456acf84fcc0080818b854bc8f
ARG GH_VERSION=2.103.3
ARG GH_SHA256=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d
# The gate's Terraform contract runs `mise exec -- terraform`; mise installs the repo's pinned
# Terraform on first use (the principal's own mise release, its published SHA256).
ARG MISE_VERSION=2026.3.9
ARG MISE_SHA256=941d8f0ddb25755b471b8245e847efcaf3d985d78ec24f2858a4316691a0b2bf
COPY --from=node /opt/node /usr/local
COPY --from=bun /opt/bun /usr/local
# The verifier image's uv pin: the gate runs its suites through `uv run`.
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /usr/local/bin/uv
ENV COREPACK_HOME=/opt/corepack
# Review (STA-342), shown invalid: uv has a single managed-Python dir with no read-only
# fallback; production roles run as root (USER 0:0) and non-root evals pin this repo's
# `.python-version` (matching COREPACK_HOME above).
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python
RUN --mount=type=bind,source=pnpm-package.json,target=/opt/pnpm-package.json \
    --mount=type=bind,source=.python-version,target=/opt/python-version \
    set -eux; \
    mkdir /opt/fetch; \
    curl -fsSL --retry 8 -o /opt/fetch/docker.tgz \
      "https://download.docker.com/linux/static/stable/x86_64/docker-${DOCKER_CLI_VERSION}.tgz"; \
    echo "${DOCKER_CLI_SHA256}  /opt/fetch/docker.tgz" | sha256sum -c -; \
    tar -xzf /opt/fetch/docker.tgz -C /opt/fetch docker/docker; \
    install -m 0755 /opt/fetch/docker/docker /usr/local/bin/docker; \
    curl -fsSL --retry 8 -o /opt/fetch/gh.tgz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz"; \
    echo "${GH_SHA256}  /opt/fetch/gh.tgz" | sha256sum -c -; \
    tar -xzf /opt/fetch/gh.tgz -C /opt/fetch; \
    install -m 0755 "/opt/fetch/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh; \
    curl -fsSL --retry 8 -o /opt/fetch/mise.tgz \
      "https://github.com/jdx/mise/releases/download/v${MISE_VERSION}/mise-v${MISE_VERSION}-linux-x64.tar.gz"; \
    echo "${MISE_SHA256}  /opt/fetch/mise.tgz" | sha256sum -c -; \
    tar -xzf /opt/fetch/mise.tgz -C /opt/fetch; \
    install -m 0755 /opt/fetch/mise/bin/mise /usr/local/bin/mise; \
    rm -rf /opt/fetch; \
    pnpm_release="$(node -p 'require("/opt/pnpm-package.json").packageManager')"; \
    printf '%s\n' "$pnpm_release" | grep -Eq '^pnpm@[0-9]+\.[0-9]+\.[0-9]+\+sha512\.[0-9a-f]{128}$'; \
    corepack enable; \
    corepack install --global "$pnpm_release"; \
    chmod -R a+rX "$COREPACK_HOME"; \
    python_version="$(tr -d '\r' < /opt/python-version)"; \
    [ "$(printf '%s\n' "$python_version" | wc -l)" -eq 1 ] && printf '%s\n' "$python_version" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$' || { echo "invalid .python-version: $python_version" >&2; exit 1; }; \
    uv python install --no-bin --no-cache "$python_version"; \
    chmod -R a+rX "$UV_PYTHON_INSTALL_DIR"; \
    UV_OFFLINE=1 uv python find --no-project --managed-python "$python_version"; \
    node --version; pnpm --version; bun --version; bunx --version; gh --version; docker --version; uv --version; mise --version; \
    ls /usr/lib/postgresql
COPY images/plugin-run/start-test-postgres.sh /usr/local/bin/start-test-postgres
# The plugin tree the base no longer carries from control-plane; plugin roles read both.
COPY packages/plugins /app/packages/plugins
WORKDIR /app
ENV GE_PLUGINS_ROOT=/app/packages/plugins
# Every Claude Code plugin a plugin role pins (`[[roles.claude_plugins]]`), at its commit.
RUN python -m ge_core.claude_plugins install --dest /opt/ge/claude-plugins
# Every pinned CLI with run instructions, so a one-shot plugin's CLI need not be baked.
RUN --mount=type=cache,target=/var/cache/ge-clis,sharing=locked \
    cli_dir=$(python -c 'from ge_core.pinned_clis import CONVERSATION_CLI_DIR; print(CONVERSATION_CLI_DIR)') \
    && python -m ge_core.pinned_clis --plugins install --dest "$cli_dir" --cache /var/cache/ge-clis \
    && python -m ge_core.pinned_clis --plugins check --bindir "$cli_dir" --home-base /opt/ge/clis/check-homes \
    && rm -rf /opt/ge/clis/check-homes
ENTRYPOINT ["python", "-m", "ge_core.plugin_exec"]
