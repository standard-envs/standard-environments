# Verifier image. Under `[verifier] environment_mode = "separate"` Harbor builds
# this image from the task's tests/ directory and does NOT upload tests at run
# time — the image must ship /tests/test.sh itself.
#
# Dependencies are baked in rather than resolved by `uvx` at grade time, per
# SPEC 5.2a. When the versioned platform verifier image exists, this Dockerfile
# collapses to `FROM ge-verifier:<tag>` plus the COPY below.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

ARG CODEX_CLI_VERSION=0.147.0

# RewardKit's codex judge shells out to the Codex CLI.  The direct APEX dataset
# grader carries the CLI for exactly this reason; installing RewardKit alone
# provides only the Python adapter and leaves the first judge call failing with
# ``codex: not found``.  Pin the executable just as tightly as RewardKit.
RUN apt-get update \
    && apt-get install --no-install-recommends -y ca-certificates nodejs npm \
    && npm install --global "@openai/codex@${CODEX_CLI_VERSION}" \
    && test "$(codex --version)" = "codex-cli ${CODEX_CLI_VERSION}" \
    && rm -rf /var/lib/apt/lists/* /root/.npm

RUN pip install --no-cache-dir 'harbor-rewardkit[all]==0.1.7'

COPY . /tests/
RUN chmod +x /tests/test.sh

WORKDIR /app
