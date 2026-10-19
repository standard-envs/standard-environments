FROM ghcr.io/rocicorp/zero:1.9.0@sha256:f80683bf3ddf08be26c68ddd94589fada29a0b8a4597668b090006c09041d4cd
USER root
WORKDIR /app
COPY services/zero/package.json services/zero/package-lock.json ./
RUN npm ci --omit=dev --no-audit --no-fund
COPY services/zero/src ./src
RUN mkdir -p /data /run/ge-zero && chown -R 1000:1000 /app /data /run/ge-zero
USER 1000:1000
ENV NODE_ENV=production ZERO_REPLICA_FILE=/data/replica.db
ENTRYPOINT ["node", "--experimental-strip-types", "src/launcher.ts"]
