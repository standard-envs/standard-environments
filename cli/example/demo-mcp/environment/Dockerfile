FROM ubuntu:24.04
# pydantic 2.14.2 fixes CVE-2026-133424 and CVE-2026-133429, which 2.14.0 and 2.14.1 carry.
RUN apt-get update && apt-get install --no-install-recommends -y python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/mcp \
    && /opt/mcp/bin/pip install --no-cache-dir mcp==1.30.0 pydantic==2.14.2
COPY server.py /opt/task-tools/server.py
WORKDIR /app
