---
type: research
title: "FastAPI GHSA-f56c-v883-vx8r in the production LiteLLM proxy (STA-382), 2026-12-05"
description: "Why the gateway's LiteLLM image carried FastAPI 0.136.3, the 0.163.2 fix, how the STA-382 overlay (later extended for Pydantic in F-litellm-pydantic-cves) swaps locked wheels, and what is verified."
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
- Originally (STA-382), `images/litellm-proxy/Dockerfile` started from the already-mirrored upstream digest and installed only the locked FastAPI wheel with `uv pip install --no-deps --require-hashes` into `/app/.venv`. ENTRYPOINT, CMD, USER, Prisma and the UI stay upstream's.
- Follow-up `F-litellm-pydantic-cves` extended the same overlay to all five packages in `OVERLAY_SPECS` (`fastapi`, `pydantic`, `pydantic-core`, `typing-inspection`, `typing-extensions`). `check_overlay.py before` now refuses a base whose LiteLLM is not the pin, any overlaid package newer than the lock, or a base that already meets every overlaid package; `check_overlay.py after` verifies single `.dist-info`, `importlib.metadata`, module `__version__` (when exported), installed requirements for every overlaid package, and `litellm.proxy.proxy_server.app.openapi()`.
- On 2026-12-22 the overlay gained `dnspython`, `filelock` and `oauthlib`, and the image replaced orjson with a stand-in ([dependabot-2026-12-22](dependabot-2026-12-22.md)).
- On 2026-12-28 the base moved to upstream's `litellm:v1.112.9`, which holds no orjson, and the stand-in was removed ([dependabot-2026-12-28](dependabot-2026-12-28.md)). The overlay's packages did not change.
- `cli/tests/test_litellm_proxy_pin.py` fails until `variables.tf` records an image built from the current files and lock; `cli/tests/test_aikido_dependency_floors.py` holds `infra/litellm/uv.lock` at `0.163.2`.

## Release age

`fastapi` 0.163.2 was uploaded 2026-11-17, 18 days before this change, so Dependencies rule 2 needs no exception.

## Out of scope, same cause

Upstream's image also locks `pydantic` 2.13.4 and `cryptography` 50.0.0, older than the workspace's 2.14.0 and 50.0.2 on 2026-12-05; F-pydantic-2142-cves moved the workspace to pydantic 2.14.4, and follow-up `F-litellm-pydantic-cves` extended the `images/litellm-proxy/` overlay to swap `pydantic` 2.14.4, `pydantic-core` 2.50.5, `typing-inspection` 0.4.4, and `typing-extensions` 4.16.0 alongside FastAPI (`litellm-proxy@sha256:bead697e…`).

## Verified

- The new floor row failed on the old lock (`['0.136.3']`) and passes on the new one.
- In a scratch environment synced from the new `infra/litellm/uv.lock`, `litellm` 1.109.0 imports `proxy_server` under `fastapi` 0.163.2 and builds 729 OpenAPI paths.
- The pin test's helper checks (wheel hash selection, base refusal, dist-info assertions) pass as unit tests.
- On beast, a local build (`--no-push`) of commit `0ba945302c` ran both `check_overlay.py` checks inside the real base image: `fastapi==0.136.3` was replaced by `0.163.2`, FastAPI's own requirements (starlette, anyio, pydantic, opentelemetry-api and the rest) were met by the base, and the proxy built 729 OpenAPI paths. The source sha256 it printed, `70594575…c19b`, equals the one computed on the Mac.
- That image, started on beast with `USE_V2_MIGRATION_RESOLVER=false` against `postgres:15-alpine` listening only on a unix socket (no TCP listener) and the service's `?host=` URL form, ran `prisma migrate deploy`, answered `/health/liveliness` 200 and reported `fastapi` 0.163.2. Without a key, `GET /v1/models`, `GET /model/info` and `POST /v1/chat/completions` (bogus bearer) all answered 401. The check used a minimal config (`store_model_in_db` only, no callbacks or provider keys), and production runs Postgres 16.

- The build and push from the clean checkout of `6e8c79643d` on beast ran both checks again and pushed `ge/litellm-proxy@sha256:7975c4d388413ef61fbfc955167a5dd4e596af528ebabec8783a48dab757680c` (the path was empty before); `gcloud artifacts docker images describe` finds that digest, and `litellm_image` in `infra/litellm/gcp/variables.tf` records it beside source sha256 `70594575…c19b`, which turns `cli/tests/test_litellm_proxy_pin.py` green.
- Before the change, the public gateway (revision `ge-litellm-poc-00012-sn4`, image `litellm-database@sha256:ff314575…`) answered `/model/info` without a key 404, `/v1/models` without a key 401, and a bogus key 401 on `/v1/models` and `/v1/chat/completions`.

## Not yet verified

- The Cloud Run revision starting on the new image after the merge's `gateway` deploy job, and the same public smoke after it.
