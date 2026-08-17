FROM python:3.12-slim

RUN pip install --no-cache-dir "mcp>=1.9,<2"

COPY mcp/server.py /opt/mcp/server.py

WORKDIR /app
