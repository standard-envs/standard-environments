# Supply an immutable APEX environment base; send only the listed build inputs.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
USER root
COPY packages/ge-core/src/ge_core/benchmark_agents/install_archipelago.sh /tmp/install_archipelago.sh
RUN sh /tmp/install_archipelago.sh
COPY scripts/agents/recipes/apex_bridge.py /usr/local/lib/ge-apex-bridge.py
COPY scripts/agents/recipes/apex-mcp.json /usr/local/lib/apex-mcp.json
COPY scripts/agents/recipes/apex_bridge_start.sh /usr/local/bin/ge-apex-bridge-start
RUN chmod 755 /usr/local/bin/ge-apex-bridge-start
