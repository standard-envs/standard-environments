# The Next.js web app as a standalone server, built for WorkOS sign-in.
# Built by scripts/build_hosted_image.py on our registry's Debian (bookworm) Python base.
ARG BASE=us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:2986c55feb36e6cae00fa1fefb454283e4b33f35e75ff8bdd123b134130be301

# Node is .nvmrc's release from nodejs.org, refused unless its pinned SHA256 matches.
FROM ${BASE} AS node
ARG TARGETARCH
COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

FROM ${BASE} AS build
COPY --from=node /opt/node /usr/local

WORKDIR /repo/web
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
COPY web/patches ./patches
RUN corepack enable && pnpm install --frozen-lockfile
COPY web ./
COPY services/zero/src /repo/services/zero/src/
RUN ln -s /repo/web/node_modules /repo/services/zero/node_modules
COPY packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json /repo/packages/ge-cli-core/src/ge_cli_core/
COPY packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json /repo/packages/ge-cli-core/src/ge_cli_core/
COPY packages/plugins/run-analysis/tests/fixtures/ /repo/packages/plugins/run-analysis/tests/fixtures/
COPY services/api/src/ge_api/docs_seed.json /repo/services/api/src/ge_api/
COPY services/api/src/ge_api/docs_public.json /repo/services/api/src/ge_api/
COPY services/api/src/ge_api/docs_seed/*.json /repo/services/api/src/ge_api/docs_seed/
ENV GE_IDENTITY__BACKEND=oidc GE_WEB_STANDALONE=1 NEXT_TELEMETRY_DISABLED=1
ARG NEXT_PUBLIC_GE_ZERO_URL=
ENV NEXT_PUBLIC_GE_ZERO_URL=${NEXT_PUBLIC_GE_ZERO_URL}
RUN pnpm build

FROM ${BASE}

# uid 1000: the VM's web-egress rule and compose's user key on it.
RUN groupadd --gid 1000 node && useradd --uid 1000 --gid node --create-home node
COPY --from=node /opt/node/bin/node /usr/local/bin/node
# The release version refreshes apt when the package plan is unavailable.
ARG GE_CONTENT_VERSION
ARG GE_APT_PACKAGES
ARG GE_APT_PLAN_SHA256
# Bind the CA refresh to the package plan used to name the image.
RUN --mount=type=bind,source=scripts/hosted_image_apt.sh,target=/opt/ge-apt.sh \
    /bin/sh /opt/ge-apt.sh install "$GE_APT_PLAN_SHA256" $GE_APT_PACKAGES
WORKDIR /app
COPY --from=build --chown=node:node /repo/web/.next/standalone ./
COPY --from=build --chown=node:node /repo/web/.next/static ./web/.next/static
COPY --from=build --chown=node:node /repo/web/public ./web/public
COPY --from=build --chown=node:node /repo/services/api/src/ge_api/docs_seed.json ./services/api/src/ge_api/
COPY --from=build --chown=node:node /repo/services/api/src/ge_api/docs_public.json ./services/api/src/ge_api/
COPY --from=build --chown=node:node /repo/services/api/src/ge_api/docs_seed ./services/api/src/ge_api/docs_seed
# Lets the next release's web listen on this port beside this one (ge-release.sh).
COPY images/web/reuse-port.cjs ./reuse-port.cjs
COPY images/web/register.mjs ./register.mjs

LABEL org.opencontainers.image.title="ge-web" \
      ge.content_version="${GE_CONTENT_VERSION}"

ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=127.0.0.1 PORT=3000
USER node
CMD ["node", "--require", "./reuse-port.cjs", "--import", "./register.mjs", "web/server.js"]
