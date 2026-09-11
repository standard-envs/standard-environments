FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        unzip \
        ripgrep \
        poppler-utils \
        tmux \
    && rm -rf /var/lib/apt/lists/*

# Document toolchain: the workspace is xlsx / docx / pptx / pdf, so the agent
# needs to be able to read and write all of them without network access.
RUN pip install --no-cache-dir \
        openpyxl==3.1.5 \
        python-docx==1.1.2 \
        python-pptx==1.0.2 \
        pypdf==5.1.0 \
        pandas==2.2.3 \
        odfpy==1.4.1

WORKDIR /app

# The APEX world: company file share plus the mail / chat / calendar state that
# the original benchmark exposed as separate applications.
COPY world/filesystem/ /app/workspace/
COPY world/apps/ /app/apps/

# Task-specific input files supplied by APEX alongside the world.
COPY task_files/ /app/workspace/

# Deliverable slots. Pre-created so that a no-op agent produces an empty answer
# (scored 0.0) rather than a missing artifact (which would error collection).
RUN mkdir -p /app/outputs && touch /app/response.md
