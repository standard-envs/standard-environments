# Verifier image. Under `[verifier] environment_mode = "separate"` Harbor builds
# this image from the task's tests/ directory and does NOT upload tests at run
# time — the image must ship /tests/test.sh itself.
#
# Dependencies are baked in rather than resolved by `uvx` at grade time, per
# SPEC 5.2a. When the versioned platform verifier image exists, this Dockerfile
# collapses to `FROM ng/verifier:<tag>` plus the COPY below.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir 'harbor-rewardkit[all]==0.1.7'

COPY . /tests/
RUN chmod +x /tests/test.sh

WORKDIR /app
