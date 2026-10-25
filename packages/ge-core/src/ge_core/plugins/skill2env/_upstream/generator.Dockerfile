# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
# GE modification: lock the multiarch base, Debian snapshot and npm integrity inputs.
# The base image sha256:55fb5f5a527ea2c5c4a95f963e48ef90aa38c7b346054fdc8ee9957a2b55d205
# was built 2026-10-21T11:34:33Z; the Debian snapshot must not be older.

FROM node:24.22.1-bookworm-slim@sha256:55fb5f5a527ea2c5c4a95f963e48ef90aa38c7b346054fdc8ee9957a2b55d205

ARG CODEX_VERSION

COPY generator-package.json /opt/skill2env/package.json
COPY generator-package-lock.json /opt/skill2env/package-lock.json

RUN node -e 'if(process.env.CODEX_VERSION !== require("/opt/skill2env/package.json").dependencies["@openai/codex"])process.exit(1)' \
    && sed -i \
        -e 's|http://deb.debian.org/debian-security|http://snapshot.debian.org/archive/debian-security/20261022T000000Z|g' \
        -e 's|http://deb.debian.org/debian|http://snapshot.debian.org/archive/debian/20261022T000000Z|g' \
        /etc/apt/sources.list.d/debian.sources \
    && printf 'Acquire::Check-Valid-Until "false";\n' > /etc/apt/apt.conf.d/99snapshot \
    && apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        file \
        gh \
        git \
        git-lfs \
        jq \
        tar \
        unzip \
        wget \
    && npm ci --prefix /opt/skill2env --ignore-scripts --no-audit --no-fund \
    && ln -s /opt/skill2env/node_modules/.bin/codex /usr/local/bin/codex \
    && mkdir -p /root/.codex \
    && rm -rf /var/lib/apt/lists/* /root/.npm

WORKDIR /workspace

ENTRYPOINT ["codex"]
