# The shared runtime for hosted images: Python, the ge-core execution wheels and
# the pinned toolchain support, with no application, migration or plugin code.
FROM us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/python@sha256:cc9dffa47c8294ba9bb795a8dfaeb7b76f2b30acade2c52a461a2999d127eb00

ARG GE_CONTENT_VERSION
LABEL org.opencontainers.image.title="ge-runtime" \
      ge.content_version="${GE_CONTENT_VERSION}"

USER 0:0
ARG GE_APT_PACKAGES
ARG GE_APT_PLAN_SHA256
RUN --mount=type=bind,source=scripts/hosted_image_apt.sh,target=/opt/ge-apt.sh \
    /bin/sh /opt/ge-apt.sh install "$GE_APT_PLAN_SHA256" $GE_APT_PACKAGES

# The runtime uid needs a passwd entry and a home: Harbor expands `~` on import.
RUN groupadd --gid 65532 ge \
    && useradd --uid 65532 --gid 65532 --home-dir /home/ge --create-home \
        --shell /usr/sbin/nologin ge

COPY runner-code /opt/ge/runner-code
COPY stage /stage
# `--no-deps`: the export is complete, and pip would put back orjson, which the lock leaves out.
RUN set -eux; \
    pip install --no-cache-dir --no-deps --require-hashes --requirement /stage/requirements.txt; \
    pip install --no-cache-dir --no-deps /stage/*.whl; \
    pip install --no-cache-dir --no-deps /opt/ge/runner-code/*.whl; \
    install -D -m 0644 /stage/harbor-wheels.json /opt/ge/harbor-wheels.json; \
    rm -rf /stage

ENV GE_RUNNER__CODE_WHEELS_DIR=/opt/ge/runner-code
ENV GE_RUNNER_METADATA=/opt/ge/runner-code/runner-contract.json

USER 65532:65532
