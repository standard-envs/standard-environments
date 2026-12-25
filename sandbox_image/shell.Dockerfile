# Platform-owned Ubuntu 26.04 sandbox shell base image (ADR-0090).
# Replaces discontinued docker.io/sbx/shell-image for linux/amd64 sandboxes.

FROM --platform=linux/amd64 ubuntu:26.04@sha256:59ece4bf6b7ecc5850550e13c2703fd252715fa4b0108bddb402651f68274c4c AS node

ARG DEBIAN_FRONTEND=noninteractive
ARG TARGETARCH=amd64

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
      ca-certificates=20261130ubuntu0.26.04.1 \
      python3=3.14.3-0ubuntu2 \
    && rm -rf /var/lib/apt/lists/*

COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

FROM --platform=linux/amd64 ubuntu:26.04@sha256:59ece4bf6b7ecc5850550e13c2703fd252715fa4b0108bddb402651f68274c4c

ARG DEBIAN_FRONTEND=noninteractive
# Pinned versions (>14 days old as of 2026-12-22; gh matches images/plugin-run/Dockerfile).
ARG DOCKER_GPG_SHA256=1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570
ARG DOCKER_CLI_VERSION=5:29.7.2-1~ubuntu.26.04~resolute
ARG DOCKER_BUILDX_VERSION=0.38.1-1~ubuntu.26.04~resolute
ARG DOCKER_COMPOSE_VERSION=5.6.1-1~ubuntu.26.04~resolute
ARG GH_VERSION=2.103.3
ARG GH_SHA256=4c806978ffce1cec70853302a56d70ac6da4f19bae7adca4e1a8ab00633dd91d

RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      build-essential=12.12ubuntu2.26.04.2 \
      ca-certificates=20261130ubuntu0.26.04.1 \
      curl=8.18.0-1ubuntu2.9 \
      git=1:2.53.0-1ubuntu1.2 \
      gnupg=2.4.8-4ubuntu3.2 \
      jq=1.8.1-4ubuntu2.2 \
      make=4.4.1-3 \
      openssh-client=1:10.2p1-2ubuntu3.8 \
      procps=2:4.0.4-9ubuntu1 \
      psmisc=23.7-2ubuntu2 \
      python3=3.14.3-0ubuntu2 \
      python3-pip=25.1.1+dfsg-1ubuntu2 \
      ripgrep=15.1.0-1ubuntu1 \
      rsync=3.5.2+ds1-2ubuntu0.26.04.1 \
      socat=1.8.1.1-1ubuntu0.1 \
      sudo=1.9.17p2-1ubuntu3.3 \
      tini=0.19.0-6 \
      unzip=6.0-29ubuntu1; \
    mkdir -p /etc/apt/keyrings /opt/fetch; \
    curl -fsSL --retry 8 -o /opt/fetch/docker.gpg https://download.docker.com/linux/ubuntu/gpg; \
    echo "${DOCKER_GPG_SHA256}  /opt/fetch/docker.gpg" | sha256sum -c -; \
    gpg --dearmor -o /etc/apt/keyrings/docker.gpg /opt/fetch/docker.gpg; \
    chmod a+r /etc/apt/keyrings/docker.gpg; \
    echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu resolute stable" \
      > /etc/apt/sources.list.d/docker.list; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
      "docker-ce-cli=${DOCKER_CLI_VERSION}" \
      "docker-buildx-plugin=${DOCKER_BUILDX_VERSION}" \
      "docker-compose-plugin=${DOCKER_COMPOSE_VERSION}"; \
    rm -rf /opt/fetch /var/lib/apt/lists/*

# Extract gh with Python's tarfile (Ubuntu 26.04 GNU tar hits ENOSYS under amd64 emulation).
RUN set -eux; \
    mkdir -p /opt/fetch; \
    curl -fsSL --retry 8 -o /opt/fetch/gh.tgz \
      "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz"; \
    echo "${GH_SHA256}  /opt/fetch/gh.tgz" | sha256sum -c -; \
    python3 -c 'import os, shutil, sys, tarfile; \
      ver = sys.argv[1]; \
      tf = tarfile.open("/opt/fetch/gh.tgz", "r:gz"); \
      src = tf.extractfile(f"gh_{ver}_linux_amd64/bin/gh"); \
      out = open("/usr/local/bin/gh", "wb"); \
      shutil.copyfileobj(src, out); \
      out.close(); src.close(); tf.close(); \
      os.chmod("/usr/local/bin/gh", 0o755)' "${GH_VERSION}"; \
    rm -rf /opt/fetch

COPY --from=node /opt/node /usr/local
COPY --from=ghcr.io/astral-sh/uv:0.13.5@sha256:32a7bb39b496babbd997b0a39a4d66c126bdaf5661b302bf6f06abda8deca6ff /uv /uvx /usr/local/bin/

# Remove stock UID 1000 ubuntu user, create non-root agent, sudoers and persistent env hooks.
RUN set -eux; \
    userdel -r ubuntu; \
    groupadd -g 1000 agent; \
    getent group docker >/dev/null || groupadd docker; \
    useradd -m -u 1000 -g agent -G sudo,docker -s /bin/bash agent; \
    printf '%s\n' 'agent ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/agent; \
    printf '%s\n' \
      'Defaults env_keep += "http_proxy https_proxy no_proxy SSL_CERT_FILE NODE_EXTRA_CA_CERTS REQUESTS_CA_BUNDLE JAVA_TOOL_OPTIONS NODE_USE_ENV_PROXY"' \
      > /etc/sudoers.d/proxyconfig; \
    chmod 0440 /etc/sudoers.d/agent /etc/sudoers.d/proxyconfig; \
    visudo -c; \
    install -o agent -g agent -m 0644 /dev/null /etc/sandbox-persistent.sh; \
    printf '%s\n' '[ -r /etc/sandbox-persistent.sh ] && . /etc/sandbox-persistent.sh' \
      > /etc/profile.d/sandbox-persistent.sh; \
    chmod 0644 /etc/profile.d/sandbox-persistent.sh; \
    cp /etc/bash.bashrc /etc/bash.bashrc.orig; \
    { printf '%s\n' '[ -r /etc/sandbox-persistent.sh ] && . /etc/sandbox-persistent.sh'; cat /etc/bash.bashrc.orig; } \
      > /etc/bash.bashrc; \
    rm -f /etc/bash.bashrc.orig; \
    printf '\n%s\n' '[ -r /etc/sandbox-persistent.sh ] && . /etc/sandbox-persistent.sh' \
      >> /home/agent/.bashrc; \
    printf '%s\n' '[ -r "$HOME/.bashrc" ] && . "$HOME/.bashrc"' \
      > /home/agent/.bash_profile; \
    chown agent:agent /home/agent/.bashrc /home/agent/.bash_profile; \
    chmod 0644 /home/agent/.bash_profile; \
    install -d -o agent -g agent -m 0755 \
      /home/agent/.local/bin \
      /home/agent/workspace \
      /usr/local/share/npm-global

ENV BASH_ENV=/etc/sandbox-persistent.sh \
    NPM_CONFIG_PREFIX=/usr/local/share/npm-global \
    PATH=/home/agent/.local/bin:/usr/local/share/npm-global/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    NO_PROXY=localhost,127.0.0.1,::1,172.17.0.0/16

USER agent
WORKDIR /home/agent/workspace
ENTRYPOINT ["tini", "--"]
CMD ["bash"]
