# The Next.js web app as a standalone server, built for WorkOS sign-in.
# Built by scripts/build_hosted_image.py; the base is mirrored into Artifact Registry.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/node@sha256:bb6834c0669aa71cbc8d94606561a721adf489f6b93d7b8b825f0cf1b498c2c4 AS build

WORKDIR /repo/web
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
RUN corepack enable && pnpm install --frozen-lockfile
COPY web ./
COPY packages/ge-core/src/ge_core/sensitive-key-policy.json /repo/packages/ge-core/src/ge_core/
ENV GE_IDENTITY__BACKEND=oidc GE_WEB_STANDALONE=1 NEXT_TELEMETRY_DISABLED=1
RUN pnpm build

FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/node@sha256:bb6834c0669aa71cbc8d94606561a721adf489f6b93d7b8b825f0cf1b498c2c4

ARG GE_SOURCE_COMMIT
WORKDIR /app
COPY --from=build --chown=node:node /repo/web/.next/standalone ./
COPY --from=build --chown=node:node /repo/web/.next/static ./web/.next/static
COPY --from=build --chown=node:node /repo/web/public ./web/public

LABEL org.opencontainers.image.title="ge-web" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

ENV NODE_ENV=production NEXT_TELEMETRY_DISABLED=1 HOSTNAME=127.0.0.1 PORT=3000
USER node
CMD ["node", "web/server.js"]
