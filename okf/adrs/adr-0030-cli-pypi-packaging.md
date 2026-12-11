---
type: adr
title: "ADR-0030: CLI PyPI Packaging, Starting from a Light Import Boundary"
description: "se --help imports no package ge-cli-core alone lacks, such as Harbor or GCP, and se registry and se okf are offered only where their packages are installed; the rest of the PyPI path waits on open decisions."
resource: "cli/src/ge_cli/main.py"
tags:
  - adr
  - cli
  - packaging
timestamp: "2026-12-11"
status: stable
sources:
  - "cli/src/ge_cli/main.py"
  - "cli/src/ge_cli/_registry.py"
  - "cli/src/ge_cli/_push.py"
  - "packages/ge-core/src/ge_core/task_layout.py"
  - "packages/ge-core/src/ge_core/bundle.py"
  - "packages/ge-core/src/ge_core/repo_manifest.py"
related:
  - "okf/architectures/harbor-harness-matrix.md"
links:
  - "https://linear.app/standard-environments/issue/STA-296"
  - "https://linear.app/standard-environments/issue/STA-769"
  - "https://linear.app/standard-environments/issue/STA-778"
---

# ADR-0030: CLI PyPI Packaging, Starting from a Light Import Boundary

## Status

Accepted for the import boundary only, agreed on
[STA-296](https://linear.app/standard-environments/issue/STA-296) (the 2026-12-04 plan) and built
in [STA-778](https://linear.app/standard-environments/issue/STA-778). The later steps under
"Planned, not decided" wait on the open decisions listed there.

## Context

`se` is meant to install from PyPI. Before this change, `se --help` imported Harbor, Google
Cloud, gRPC, `pydantic_settings` and `ge_okf` before it printed anything, and a fresh install
without the monorepo failed on the first of them. There were four ways in:

- `ge_cli._push` read five constants and `is_skill_folder` from `ge_core.bundle`, which imports
  Harbor through `ge_core.harbor.image_sources`;
- `ge_core.repo_manifest` read `REQUIRED_TASK_FILES` from the same module;
- `main.py` imported the gateway smoke, `Settings` and the harness registry for `se registry`;
- `main.py` imported `ge_okf.cli` for `se okf`.

A warm `se --help` took 1.02 to 1.09 s on the lane VM (STA-769).

## Decision

- **Bundle constants.** `MAX_BUNDLE_BYTES`, `MAX_BUNDLE_DECOMPRESSED_BYTES`, `REQUIRED_TASK_FILES`,
  `SKILL_FILE`, `MAX_SKILL_OVERLAY_BYTES` and `is_skill_folder` live in `ge_core.task_layout`.
  It imports only the standard library. `ge_core.bundle` re-exports them as `X as X`, so its
  importers are unchanged. `_push` and `repo_manifest` import them from `task_layout`.
- **Registry commands.** `se registry refresh-harnesses` and `smoke-gateway` live in
  `ge_cli/_registry.py`. That module imports `Settings`, `refresh_harness_registry` and
  `run_gateway_smoke` inside the command bodies, so loading it takes about 7 ms.
- **Groups beyond the base CLI.** They are rows of one table, `_EXTRA_GROUPS` in
  `ge_cli/main.py`: name, module, attribute, required package and help.
  - `registry` requires `ge_cloud_run_identity`.
  - `okf` requires `ge_okf`.
  - `main.py` adds a group only when `importlib.util.find_spec` finds its package. `find_spec`
    locates the package without importing it.
  - A monorepo checkout lists both, after `models`.
  - An install with neither package lists neither group. That is `se` once it depends on
    `ge-cli-core` alone (planned PR 2c). Until then, `ge-cli` requires `ge-core`, which brings
    `ge_cloud_run_identity`, so any install of today's wheel still lists `registry` and can
    run it.
  - The next such group is a new row, not another special case.
- **The test that holds the boundary.** `cli/tests/test_import_boundary.py` runs `se --help` in
  a fresh interpreter that marks those packages unimportable, as they will be once `se` depends
  on `ge-cli-core` alone. It checks that help still runs, that none of them loads, and that
  neither group is listed.

## Planned, not decided

The STA-769 research plans these as later PRs. Each waits on a decision still open on STA-296:

- **D1, move style.** Move a small contracts package, `ge-cli-core`, out of `ge_core` in three
  slices. Undecided: delete each old path and rewrite its importers, or leave a re-export at
  every old path.
- **D2, Harbor.** How a PyPI user gets Harbor: an optional extra pinned to upstream Harbor once
  it is 14 days old, or the fork published.
- **D3, licence.** The licence for the published packages.
- **D6, names and publishing.** The package names and Trusted Publishing on TestPyPI and then
  PyPI, released on a tag.

## Alternatives considered

- **Keep `se okf` and `se registry` imported at module level:** an install without their packages cannot start.
- **A special case per group** (`try: import ge_okf`): two copies of one rule, and importing
  the package to test for it pays the cost the boundary removes.
- **Lazy-load `okf` in the monorepo too:** Typer needs the group object to list the group in
  help, so the monorepo keeps paying for it: 37 to 43 ms on the lane VM, beyond what `se`
  already imports.

## Consequences

- With the packages `ge-cli-core` alone lacks marked unimportable, `se --help` imports none of
  them and lists neither group.
- On the lane VM, a warm `se --help` now takes 0.41 to 0.45 s in the monorepo, down from 1.02 to
  1.09 s. With those packages unimportable it takes 0.36 to 0.38 s.
- `se okf` and `se registry` behave as before in a monorepo checkout.
- A test that patches the gateway smoke patches `ge_cli._gateway_smoke.run_gateway_smoke`.
