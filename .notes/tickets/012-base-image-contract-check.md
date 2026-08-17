---
id: 012
title: Certify a base image against the five-verb contract
spec: "D16, §5.3f, §5.3e"
depends_on: []
estimate: M
---

## Context
D16 makes every environment base image implement the same five verbs — `entrypoint`,
`stage`, `mcp <name>`, `collect`, optional `import` — so task bundles stay structurally
identical across images and `task.toml` can be generated mechanically. The spec is blunt
about the failure modes: an image missing `collect` produces tasks that grade empty, and one
whose `stage` does not block produces flaky races. Both are supposed to fail at review,
mechanically. Nothing checks this today; `environment_images` records identity and
provenance but says nothing about capability.

## Scope
In:
- A checker (CLI subcommand or script under `scripts/`) that, given an image reference,
  verifies each verb: the executables exist on `PATH`, `stage` exits non-zero until staging
  completes (the healthcheck barrier), `collect` produces a single archive at the declared
  path, and `mcp <name>` starts a server over stdio for each name the image advertises.
- Record the outcome on `environment_images`: `contract_version`, `contract_checked_at`,
  `contract_ok`, and the per-verb detail as a small normalized child table or a text summary
  (this is category B — do not reach for a jsonb blob).
- Run it against `apex-agents-env:0.2.0` (present locally, 20.7 GB) and record the result.
- A `ge-minimal` stub image and its check run, proving the contract "degrades cleanly to
  almost-nothing" (§5.3f item 3) rather than being apex-shaped by accident.

Not in:
- Building the app catalog, or any second base image beyond `ge-minimal`.
- Security scanning of images (§5.4 catalog promotion) — that is a different review.

## Acceptance
```
uv run python -m ge_api.cli image check apex-agents-env:0.2.0     # or scripts/check-image.py
```
exits 0 and prints one line per verb with `ok`/`missing`, including `collect: ok
(/usr/local/bin/apex-collect)`. Running it against `python:3.12-slim` exits non-zero and
reports all five verbs missing.

```
psql -U ge -d ge -c "select reference, contract_ok, contract_checked_at from environment_images"
```
shows `apex-agents-env:0.2.0 | t | <timestamp>`.

```
uv run pytest services/api/tests/test_environment_images.py -q
```
passes, including a test that an image with `contract_ok = false` cannot be recorded as
certified.

## Notes
- Existing tables: `EnvironmentImage` (`services/api/src/ge_api/db/tables/catalog.py:333`)
  and `TaskEnvironmentImage` (`:424`). Resolution logic: `services/api/src/ge_api/services/images.py`.
- Apex's verbs are visible in a real bundle: `[[verifier.collect]] command =
  "/usr/local/bin/apex-collect"` and the `[environment.healthcheck]` hook — see
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/cw134-aditi-01/task.toml`.
- §5.3f explains why each verb encodes a Harbor constraint (upload only happens when
  `docker_image` is set *and* `environment/` has no Dockerfile; the healthcheck is the only
  hook late enough to see the upload and early enough to block the agent). The checker's
  error messages should say which constraint a missing verb violates.
