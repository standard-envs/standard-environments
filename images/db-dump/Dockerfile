# The nightly database dump job (infra/db-dumps/dump.sh), on the control-plane image's
# mirrored base; built by scripts/build_hosted_image.py db-dump.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG CLOUD_SQL_PROXY_VERSION=2.25.0
ARG CLOUD_SQL_PROXY_SHA256=091a9a12eddab6c028b6c563a4f2dacd067e8f7689c25a3fb4afce397e1f0c60
# The PGDG signing key (fingerprint B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8) by hash;
# the client matches ge-dev-pg's POSTGRES_18_4, since pg_dump must share its major.
ARG PGDG_ASC_SHA256=0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76
ARG POSTGRESQL_CLIENT_VERSION=18.4-1.pgdg13+1
ARG GE_SOURCE_COMMIT

# curl and ca-certificates stay unpinned, as in images/control-plane (#533 review): Debian's
# mirrors keep only each package's current version, so a pin breaks the next rebuild.
# The image itself is pinned by digest in db_dump_image; the PGDG client is pinned.
RUN set -eux; \
    apt-get update; \
    apt-get install --no-install-recommends -y ca-certificates curl; \
    curl -fsSL --proto '=https' -o /usr/share/keyrings/pgdg.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc; \
    echo "${PGDG_ASC_SHA256}  /usr/share/keyrings/pgdg.asc" | sha256sum -c -; \
    echo "deb [signed-by=/usr/share/keyrings/pgdg.asc] https://apt.postgresql.org/pub/repos/apt trixie-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list; \
    apt-get update; \
    apt-get install --no-install-recommends -y "postgresql-client-18=${POSTGRESQL_CLIENT_VERSION}"; \
    rm -rf /var/lib/apt/lists/*; \
    pg_dump --version

RUN set -eux; \
    curl -fsSL --proto '=https' -o /usr/local/bin/cloud-sql-proxy \
      "https://storage.googleapis.com/cloud-sql-connectors/cloud-sql-proxy/v${CLOUD_SQL_PROXY_VERSION}/cloud-sql-proxy.linux.amd64"; \
    echo "${CLOUD_SQL_PROXY_SHA256}  /usr/local/bin/cloud-sql-proxy" | sha256sum -c -; \
    chmod 0755 /usr/local/bin/cloud-sql-proxy; \
    cloud-sql-proxy --version

COPY infra/db-dumps/dump.sh /usr/local/bin/ge-db-dump

LABEL org.opencontainers.image.title="ge-db-dump" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

USER 65532:65532
ENTRYPOINT ["/usr/local/bin/ge-db-dump"]
