# One GitHub Actions runner for one review job (code-review.yml, open-code-review.yml),
# run on a Batch VM the API starts; PR-authored code runs here, so it holds no credential.
# Ubuntu 24.04 is the release GitHub's `ubuntu-latest` is (the 2026-10-24 build).
ARG UBUNTU=ubuntu:24.04@sha256:fe81560990fae86dc4743202b2cb4d3df98d0bcf949173cecef15ce1127ef852

# Node is .nvmrc's release from nodejs.org, refused unless its pinned SHA256 matches
# (the web image's installer): both workflows call node and npm before any setup step.
FROM ${UBUNTU} AS node
RUN set -eux; \
    apt-get update; \
    apt-get install --no-install-recommends -y ca-certificates python3; \
    rm -rf /var/lib/apt/lists/*
COPY .nvmrc images/web/fetch_node.py images/web/node-releases.json /build/
RUN python3 /build/fetch_node.py /build/.nvmrc /build/node-releases.json /opt/node

FROM ${UBUNTU}

ARG GE_SOURCE_COMMIT
LABEL org.opencontainers.image.title="ge-review-runner" \
      ge.source_commit="${GE_SOURCE_COMMIT}"

# The runner release is 14 days old or more when pinned; its SHA256 is the release notes'.
ARG RUNNER_VERSION=2.338.2
ARG RUNNER_SHA256=baebf204307bac6193480852732f0aba2ae97b6c5597c244f4d5558390147c40
# The tools the two workflows call that no setup action installs, and the archivers those
# actions unpack with. The `runner` user has GitHub's uid and its passwordless sudo.
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
      ca-certificates curl git jq make python3 sudo tar unzip xz-utils zstd; \
    useradd --create-home --uid 1001 --shell /bin/bash runner; \
    echo "runner ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/runner; \
    chmod 0440 /etc/sudoers.d/runner; \
    mkdir /home/runner/actions-runner; \
    curl -fsSL --retry 8 -o /home/runner/runner.tar.gz "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-linux-x64-${RUNNER_VERSION}.tar.gz"; \
    echo "${RUNNER_SHA256}  /home/runner/runner.tar.gz" | sha256sum -c -; \
    tar -xzf /home/runner/runner.tar.gz -C /home/runner/actions-runner; \
    rm -f /home/runner/runner.tar.gz; \
    DEBIAN_FRONTEND=noninteractive /home/runner/actions-runner/bin/installdependencies.sh; \
    rm -rf /var/lib/apt/lists/*; \
    chown -R runner:runner /home/runner/actions-runner

# Owned by `runner`, so `npm install -g` needs no sudo, as on a hosted runner.
COPY --from=node --chown=runner:runner /opt/node /opt/node
ENV PATH=/opt/node/bin:${PATH}
COPY --chmod=0755 images/review-runner/entrypoint.sh /usr/local/bin/review-runner

USER runner
WORKDIR /home/runner/actions-runner
ENTRYPOINT ["/usr/local/bin/review-runner"]
