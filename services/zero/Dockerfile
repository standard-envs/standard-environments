# Node is .nvmrc's release, Alpine's musl build, refused unless its pinned SHA256 matches.
# Zero's upstream image ships Node 22.23.4, older than .nvmrc's release.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:2986c55feb36e6cae00fa1fefb454283e4b33f35e75ff8bdd123b134130be301 AS node
ARG TARGETARCH
ARG NODE_LIBC=musl
COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

FROM ghcr.io/rocicorp/zero:1.12.0@sha256:213d3bc4c667458c2ca6b65c963db4e484298dc25586f3cd93033bbdeaf32cb1
USER root
COPY --from=node /opt/node/bin/node /usr/local/bin/node
WORKDIR /app
COPY services/zero/package.json services/zero/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/zero/src ./src
RUN mkdir -p /data /run/ge-zero && chown -R 1000:1000 /app /data /run/ge-zero
ARG GE_CONTENT_VERSION
ARG GE_APK_SHA256_CA_CERTIFICATES_BUNDLE
# Installs only the bundle file whose SHA-256 the content tag hashed and fails on any other,
# so the image holds what its tag names; the version stays unpinned (zero-display-sync.md).
# Review note (PR 2111): apk matches a local file by its checksum, not its version, so a base
# holding this version built from other bytes is replaced, not kept: apk-tools 3.0.8 printed
# "Replacing ... (20261020-r0 -> 20261020-r0)" and rewrote the bundle (checked 2026-11-17).
RUN apk fetch --no-cache --stdout ca-certificates-bundle > ca-certificates-bundle.apk \
    && echo "$GE_APK_SHA256_CA_CERTIFICATES_BUNDLE  ca-certificates-bundle.apk" | sha256sum -c - \
    && apk add --no-cache ./ca-certificates-bundle.apk \
    && rm ca-certificates-bundle.apk
USER 1000:1000
ENV NODE_ENV=production ZERO_REPLICA_FILE=/data/replica.db
ENTRYPOINT ["node", "--experimental-strip-types", "src/launcher.ts"]
