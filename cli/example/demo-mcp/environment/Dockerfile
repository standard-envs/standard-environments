FROM ubuntu:24.04
# pydantic 2.14.4 keeps 2.14.2's fix for CVE-2026-133424 and CVE-2026-133429 and takes jiter 0.19.0.
# No unit test builds this image (Tests 9): the demo's oracle runs the SDK client against this server.
RUN apt-get update && apt-get install --no-install-recommends -y python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -m venv /opt/mcp \
    && /opt/mcp/bin/pip install --no-cache-dir mcp==2.3.0 pydantic==2.14.4
COPY server.py /opt/task-tools/server.py
WORKDIR /app
