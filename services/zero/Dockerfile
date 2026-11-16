# Node is .nvmrc's release, Alpine's musl build, refused unless its pinned SHA256 matches.
# Zero's upstream image ships Node 22.23.4, older than .nvmrc's release.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:2986c55feb36e6cae00fa1fefb454283e4b33f35e75ff8bdd123b134130be301 AS node
ARG TARGETARCH
ARG NODE_LIBC=musl
COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

FROM ghcr.io/rocicorp/zero:1.11.3@sha256:d1ad384ea14eee10e0a3180a281ef8b943924993c06d8e47a36017b9bdcc7c55
USER root
COPY --from=node /opt/node/bin/node /usr/local/bin/node
WORKDIR /app
COPY services/zero/package.json services/zero/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/zero/src ./src
RUN mkdir -p /data /run/ge-zero && chown -R 1000:1000 /app /data /run/ge-zero
ARG GE_CONTENT_VERSION
# After GE_CONTENT_VERSION, which hashes in the bundle Alpine's index offers as the build starts,
# so a newer one reruns this (litestream's backups use it); 20261020-r0 is the first without G3.
# Unpinned and outside the 14-day rule like web's apt refresh: this is the distro trust store,
# v3.23 serves only its newest build (20260611-r0 now 404s) so a pin breaks; apk checks the index.
RUN apk upgrade --no-cache ca-certificates-bundle
USER 1000:1000
ENV NODE_ENV=production ZERO_REPLICA_FILE=/data/replica.db
ENTRYPOINT ["node", "--experimental-strip-types", "src/launcher.ts"]
