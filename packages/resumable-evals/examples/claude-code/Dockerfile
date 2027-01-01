# Example eval environment for Claude Code: the agent, its tools and a
# stateful MCP server (counter under /work/app_data) in one container.
# Build context: this directory, plus
# --build-context randpin=src/resumable_evals/shim (the randomness shim).

# libfaketime >= 0.9.11 for FAKETIME_DISABLE_SHM: Claude Code's executable
# re-execs itself under the same PID, and 0.9.10 (Debian bookworm/trixie)
# then fails creating its per-PID semaphore and exits.
FROM node:24.22.1-trixie-slim@sha256:43b9ba1142b8dcf33fa8f922ca1be85714adc444e0586c7cf7726daaeabc1bea AS libfaketime
RUN apt-get update && apt-get install -y --no-install-recommends build-essential git ca-certificates
# v0.9.14, by commit: a tag can be moved
RUN git init -q /src && git -C /src fetch -q --depth 1 https://github.com/wolfcw/libfaketime \
    c88b79b4e9cc1c94294037b4677b69185861c2a1 && git -C /src checkout -q FETCH_HEAD \
 && make -C /src/src libfaketime.so.1
COPY --from=randpin randpin.c /randpin/
RUN gcc -O2 -Wall -shared -fPIC -o /randpin/librandpin.so /randpin/randpin.c -ldl -lpthread

FROM node:24.22.1-trixie-slim@sha256:43b9ba1142b8dcf33fa8f922ca1be85714adc444e0586c7cf7726daaeabc1bea
RUN apt-get update && apt-get install -y --no-install-recommends python-is-python3 ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=libfaketime /src/src/libfaketime.so.1 /usr/local/lib/libfaketime.so.1
COPY --from=libfaketime /randpin/librandpin.so /usr/local/lib/librandpin.so
RUN npm install -g @anthropic-ai/claude-code@2.1.319 && npm cache clean --force
COPY counter_mcp_server.py /opt/eval/
RUN mkdir -p /work/app_data
WORKDIR /work
CMD ["sleep", "infinity"]
