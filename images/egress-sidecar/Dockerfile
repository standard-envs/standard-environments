# Our build of Harbor's egress-control sidecar (ticket 166). Harbor builds it
# on demand from a Docker Hub image; we never contact Docker Hub (principal
# ruling, 2026-09-03), so the VM stages this image under Harbor's own
# content-addressed name and Harbor's build step finds it already present.
# `scripts/build_egress_sidecar_image.py` copies the pinned Harbor's sidecar
# context (allowlist.txt, entrypoint.sh, bin/egress-proxy, bin/network-policy,
# bin/dns-snoop) into `harbor-sidecar/` so the runtime files always match the
# Harbor the VM runs. egress-proxy and dns-snoop need python3, which this base
# carries; gost stays for the source-build proxy in `source_network.py`.

FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG GOST_VERSION=3.2.6
ARG GOST_SHA256=b39037b0380ea001fb3c0c28441c2e10bfc694f90682739a65b53e55dce5238b
# Pin the direct Debian packages; the base digest pins inherited contents only,
# not the dependency closure resolved by apt. These are the pinned base's versions.
ARG CA_CERTIFICATES_VERSION=20250419+deb13u1
ARG CURL_VERSION=8.14.1-2+deb13u7
ARG NFTABLES_VERSION=1.1.3-1

RUN apt-get update \
    && apt-get install --no-install-recommends -y \
      ca-certificates="${CA_CERTIFICATES_VERSION}" \
      curl="${CURL_VERSION}" \
      nftables="${NFTABLES_VERSION}" \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL -o /tmp/gost.tgz \
      "https://github.com/go-gost/gost/releases/download/v${GOST_VERSION}/gost_${GOST_VERSION}_linux_amd64.tar.gz"; \
    echo "${GOST_SHA256}  /tmp/gost.tgz" | sha256sum -c -; \
    tar -xzf /tmp/gost.tgz -C /tmp gost; \
    install -m 0755 /tmp/gost /bin/gost; \
    rm -f /tmp/gost /tmp/gost.tgz; \
    /bin/gost -V; nft --version

COPY harbor-sidecar/allowlist.txt /opt/egress-sidecar/
COPY --chmod=755 harbor-sidecar/entrypoint.sh /opt/egress-sidecar/entrypoint.sh
COPY --chmod=755 harbor-sidecar/bin/egress-proxy /usr/local/bin/egress-proxy
COPY --chmod=755 harbor-sidecar/bin/network-policy /usr/local/bin/network-policy
COPY --chmod=755 harbor-sidecar/bin/dns-snoop /usr/local/bin/dns-snoop

LABEL org.opencontainers.image.title="ge-harbor-egress-sidecar"
