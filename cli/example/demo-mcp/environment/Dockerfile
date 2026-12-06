FROM ubuntu:24.04
# pydantic is pinned to main's uv.lock version; unpinned it floated to 2.14.4 and broke mcp 1.13.1.
RUN apt-get update && apt-get install --no-install-recommends -y python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/mcp \
    && /opt/mcp/bin/pip install --no-cache-dir mcp==1.30.0 pydantic==2.14.0
COPY server.py /opt/task-tools/server.py
WORKDIR /app
