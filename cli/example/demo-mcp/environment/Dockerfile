FROM ubuntu:24.04
# pydantic 2.14.4 fails mcp 1.13.1's import; 2.13.5, the newest 2.13.x, runs it.
RUN apt-get update && apt-get install --no-install-recommends -y python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/mcp \
    && /opt/mcp/bin/pip install --no-cache-dir mcp==1.13.1 pydantic==2.13.5
COPY server.py /opt/task-tools/server.py
WORKDIR /app
