FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends bash ca-certificates curl git && rm -rf /var/lib/apt/lists/* && mkdir -p /workspace/handoff /workspace/out
WORKDIR /workspace
