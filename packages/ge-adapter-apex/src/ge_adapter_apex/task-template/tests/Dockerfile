# Verifier image. Under `[verifier] environment_mode = "separate"` Harbor builds
# this image from the task's tests/ directory and does NOT upload tests at run
# time — the image must ship /tests/test.sh itself.
#
# Dependencies are baked in rather than resolved by `uvx` at grade time, per
# SPEC 5.2a. When the versioned platform verifier image exists, this Dockerfile
# collapses to `FROM ge-verifier:<tag>` plus the COPY below.
FROM node:24.14.0-trixie-slim@sha256:8c8f12cedb96c3b59642cf30d713943c2b223990c9919b96a141681f62e6e292 AS node-runtime

FROM python:3.13-slim@sha256:ffb752e139c0a19692a43af8d8523b274222dd68eebad5d583b45c2201c6e30a

COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

ARG CODEX_CLI_VERSION=0.147.0
ARG CLAUDE_CODE_VERSION=2.1.234

# RewardKit's approved judges shell out to their respective CLIs. The direct
# APEX dataset grader carries them for exactly this reason; installing
# RewardKit alone leaves first use to a mutable runtime installer. Pin both
# executables just as tightly as RewardKit.
RUN test "$(node --version)" = "v24.14.0" \
    && test "$(npm --version)" = "11.9.0" \
    && npm install --global \
        "@openai/codex@${CODEX_CLI_VERSION}" \
        "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && test "$(codex --version)" = "codex-cli ${CODEX_CLI_VERSION}" \
    && test "$(claude --version)" = "${CLAUDE_CODE_VERSION} (Claude Code)" \
    && rm -rf /root/.npm

RUN pip install --no-cache-dir 'harbor-rewardkit[all]==0.1.7'

COPY . /tests/
RUN chmod +x /tests/test.sh

WORKDIR /app
