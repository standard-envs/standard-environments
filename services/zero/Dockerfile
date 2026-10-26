FROM ghcr.io/rocicorp/zero:1.10.0@sha256:745c80f13eb53f5b74e5423d9051269aaa26cd32333fc8da4229b03800d58437
USER root
WORKDIR /app
COPY services/zero/package.json services/zero/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/zero/src ./src
RUN mkdir -p /data /run/ge-zero && chown -R 1000:1000 /app /data /run/ge-zero
USER 1000:1000
ENV NODE_ENV=production ZERO_REPLICA_FILE=/data/replica.db
ENTRYPOINT ["node", "--experimental-strip-types", "src/launcher.ts"]
