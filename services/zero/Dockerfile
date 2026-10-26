FROM ghcr.io/rocicorp/zero:1.11.3@sha256:d1ad384ea14eee10e0a3180a281ef8b943924993c06d8e47a36017b9bdcc7c55
USER root
WORKDIR /app
COPY services/zero/package.json services/zero/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/zero/src ./src
RUN mkdir -p /data /run/ge-zero && chown -R 1000:1000 /app /data /run/ge-zero
USER 1000:1000
ENV NODE_ENV=production ZERO_REPLICA_FILE=/data/replica.db
ENTRYPOINT ["node", "--experimental-strip-types", "src/launcher.ts"]
