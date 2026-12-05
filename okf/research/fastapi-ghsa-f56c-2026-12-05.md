---
type: research
title: "FastAPI GHSA-f56c-v883-vx8r in the production LiteLLM proxy (STA-382), 2026-12-05"
description: "Why the gateway's LiteLLM image carries FastAPI 0.136.3, the 0.163.2 fix, how the overlay image swaps only that wheel, and what is verified."
tags: [security, dependencies, litellm, gateway]
status: draft
sources:
  - id: advisory
    resource: "https://github.com/advisories/GHSA-f56c-v883-vx8r"
  - id: pypi-fastapi
    resource: "https://pypi.org/project/fastapi/0.163.2/"
  - id: proxy-lock
    resource: "infra/litellm/uv.lock"
  - id: proxy-pyproject
    resource: "infra/litellm/pyproject.toml"
  - id: overlay-dockerfile
    resource: "images/litellm-proxy/Dockerfile"
  - id: overlay-checks
    resource: "images/litellm-proxy/check_overlay.py"
  - id: build-script
    resource: "scripts/build_litellm_proxy_image.py"
  - id: pin-test
    resource: "cli/tests/test_litellm_proxy_pin.py"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
generated:
  by: "claude/sta-382-litellm-proxy-image"
  at: "2026-12-05T17:00:00Z"
---

# FastAPI GHSA-f56c-v883-vx8r in the production LiteLLM proxy (STA-382), 2026-12-05

`GHSA-f56c-v883-vx8r` is a quadratic-time parse of `Query`, `Header` and `Form` parameters in FastAPI, affecting `>= 0.123.2, < 0.163.2` and fixed in `0.163.2`.
`infra/litellm/uv.lock` locked `0.136.3`, and the production gateway runs a mirror of upstream's `litellm-database:v1.109.0`, whose own lock also holds `0.136.3`, so moving our lock alone changed nothing in production.

## Where FastAPI 0.136.3 ran

| Place | Before | After |
| --- | --- | --- |
| `infra/litellm/uv.lock` (dev proxy, `uv lock --check`, floor test) | 0.136.3 | 0.163.2 |
| Cloud Run `ge-litellm-<env>` image (`litellm_image`) | upstream mirror, 0.136.3 | `litellm-proxy`, 0.163.2 |
| Runtime facade (`runtime_proxy_image`), `uv.lock` | already newer | unchanged |

## Fix

- `infra/litellm/pyproject.toml` pins `fastapi==0.163.2`; the relock moved only FastAPI (125 packages resolved) and its `anyio` and `opentelemetry-api` dependencies were already locked.
- `images/litellm-proxy/Dockerfile` starts from the already-mirrored upstream digest and installs the locked FastAPI wheel with `uv pip install --no-deps --require-hashes` into `/app/.venv`. ENTRYPOINT, CMD, USER, Prisma and the UI stay upstream's.
- The build's `check_overlay.py before` refuses a base whose LiteLLM is not the pin or whose FastAPI is already the lock's or newer; `check_overlay.py after` requires exactly one `fastapi-0.163.2.dist-info`, `importlib.metadata` and the module both at 0.163.2, and `litellm.proxy.proxy_server.app.openapi()` to build.
- `cli/tests/test_litellm_proxy_pin.py` fails until `variables.tf` records an image built from the current files and lock; `cli/tests/test_aikido_dependency_floors.py` holds `infra/litellm/uv.lock` at `0.163.2`.

## Release age

`fastapi` 0.163.2 was uploaded 2026-11-17, 18 days before this change, so Dependencies rule 2 needs no exception.

## Out of scope, same cause

Upstream's image also locks `pydantic` 2.13.4 and `cryptography` 50.0.0, older than the workspace's 2.14.0 and 50.0.2. This change replaces FastAPI only.

## Verified

- The new floor row failed on the old lock (`['0.136.3']`) and passes on the new one.
- In a scratch environment synced from the new `infra/litellm/uv.lock`, `litellm` 1.109.0 imports `proxy_server` under `fastapi` 0.163.2 and builds 729 OpenAPI paths.
- The pin test's helper checks (wheel hash selection, base refusal, dist-info assertions) pass as unit tests.
- On beast, a local build (`--no-push`) of commit `0ba945302c` ran both `check_overlay.py` checks inside the real base image: `fastapi==0.136.3` was replaced by `0.163.2`, FastAPI's own requirements (starlette, anyio, pydantic, opentelemetry-api and the rest) were met by the base, and the proxy built 729 OpenAPI paths. The source sha256 it printed, `70594575…c19b`, equals the one computed on the Mac.
- That image, started on beast with `USE_V2_MIGRATION_RESOLVER=false` against `postgres:15-alpine` listening only on a unix socket (no TCP listener) and the service's `?host=` URL form, ran `prisma migrate deploy`, answered `/health/liveliness` 200 and reported `fastapi` 0.163.2. Without a key, `GET /v1/models`, `GET /model/info` and `POST /v1/chat/completions` (bogus bearer) all answered 401. The check used a minimal config (`store_model_in_db` only, no callbacks or provider keys), and production runs Postgres 16.

## Not yet verified

- The pushed image's digest and its `variables.tf` record, which wait for the build and push on beast.
- The before and after public smoke on Cloud Run, and the Cloud Run revision itself starting on the new image.
