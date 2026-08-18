# ge-minimal -- the reference implementation of the five-verb contract (D16).
#
# SPEC 5.3f item 3: "`ge-minimal` is a first-class base ... the contract must
# degrade cleanly to almost-nothing." This image is what that claim is worth.
# It is the smallest thing that implements `entrypoint`, `stage`, `mcp`,
# `collect`, and `import` completely, and `ge-image-contract` certifies it with
# the same code path it runs against the 5.4 GB apex image.
#
# **Why it exists at all, rather than certifying apex and calling it done.** A
# contract with one implementation is indistinguishable from a description of
# that implementation. Two implementations of genuinely different sizes, both
# passing, is what makes the interface an interface -- and it is what surfaced
# the fact that apex's `collect` reports success when it writes nothing (see
# runtime/ge-collect).
#
# Build:
#   docker build -t ge-minimal:0.1.0 -f images/minimal/Dockerfile images/minimal
#
# Certify:
#   uv run python -m ge_api.cli image check ge-minimal:0.1.0

FROM python:3.12-slim-bookworm

# Everything the verbs shell out to. `tar` and `coreutils` come with the base;
# curl is here for `import`, which is the one verb that needs a network.
RUN apt-get update \
    && apt-get install --no-install-recommends -y curl \
    && rm -rf /var/lib/apt/lists/*

# --- the five verbs, plus the helper they share -----------------------------
COPY runtime/ /usr/local/bin/
RUN chmod 0755 /usr/local/bin/ge-*

# --- base state roots --------------------------------------------------------
# Read by `ge-roots` and unioned with each installed MCP's own `roots` file, so
# `stage` and `collect` never name a directory a particular MCP introduced.
RUN printf '%s\n' \
        '# Base state roots. One absolute path per line.' \
        '/filesystem' \
    > /etc/ge-roots

# --- MCP servers, one drop-in directory each --------------------------------
# Adding a server means adding a directory here and rebuilding this layer alone.
# Nothing above it changes, which is the property apex's monolithic `apex-mcp`
# case statement cannot have.
COPY mcp/ /opt/ge/mcp/
RUN chmod 0755 /opt/ge/mcp/*/run

# --- the contract manifest ---------------------------------------------------
# The image declares where its verbs live and which MCP servers it advertises.
# Without this, "the executables exist on PATH" is unimplementable as a check:
# SPEC 5.3f renames the verbs per image family (`ge-*` for ours, `apex-*` for
# apex) and every task.toml names them by absolute path, so something in the
# image has to say which path. It is also what lets the workbench generate
# task.toml mechanically rather than per image.
COPY ge-contract.json /etc/ge-contract.json

# --- self-check --------------------------------------------------------------
# Fails the build rather than a grading run. An image that cannot collect is
# worth catching here, where the person who broke it is still looking.
RUN set -eux; \
    ge-roots | grep -q '^/filesystem$'; \
    ge-roots | grep -q '^/\.ge_state/echo$'; \
    ge-mcp --list | grep -q '^echo$'; \
    ! ge-mcp definitely-not-installed; \
    ! GE_SOURCE_URL= ge-import; \
    mkdir -p /filesystem && echo seed > /filesystem/seed.txt; \
    GE_COLLECT_PATH=/tmp/selfcheck.tgz ge-collect; \
    tar tzf /tmp/selfcheck.tgz | grep -q '^filesystem/seed.txt$'; \
    ! GE_COLLECT_PATH=/nonexistent/dir/x.tgz ge-collect; \
    rm -rf /tmp/selfcheck.tgz /filesystem/seed.txt /var/lib/ge

ENV GE_CONTRACT_VERSION=1
LABEL org.opencontainers.image.title="ge-minimal" \
      org.opencontainers.image.description="Minimal environment base image implementing the five-verb contract (SPEC D16 / 5.3f)." \
      org.opencontainers.image.source="https://github.com/general-environments/general-environments"

WORKDIR /app
ENTRYPOINT ["/usr/local/bin/ge-entrypoint"]
CMD ["/bin/sh"]
