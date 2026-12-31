---
type: research
title: "Package updates, 2026-12-28"
description: "Direct Python and Node pins with a minor or patch release over seven days old move, spent release-age cutoffs go, and each package held back is listed with its reason."
tags: [dependencies, dependabot]
status: draft
sources:
  - id: python-lock
    resource: "uv.lock"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: facade-image
    resource: "infra/litellm/gcp/variables.tf"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
generated:
  by: "claude/chore-package-updates-2026-12-28"
  at: "2026-12-28T17:35:00Z"
---

# Package updates, 2026-12-28

The package age rule moved from 14 days to 7 on this day. This change takes what that rule and the
old cutoffs had held back: 154 packages, direct and indirect, minor and patch releases only.

- **Cutoffs.** The root `[tool.uv.exclude-newer-package]` table is gone. Nine entries dated from the
  2026-08-30 quarantine and only kept Google and gRPC packages old. `certifi`, `pillow`, `grpcio` and
  `litellm` were security exceptions whose releases are now over seven days old.
- **diskcache 5.6.4** closes its Dependabot alert. pillow is the only package with open alerts, and
  it has no fixed release.
- **Front door.** The gateway's public service is rebuilt on the new versions and pinned by digest.

## Held back

| Package | Why |
| --- | --- |
| SQLAlchemy 2.1 | It retypes `Select` and `Row`, which gives 743 mypy errors in 143 files. |
| PyYAML 6.0.5 | It rewrites merge keys, and the Compose merge limit in `compose_networks.py` counts the old behavior. |
| mcp 2.4, fastmcp 4.2 | 12 benchmark and example images pin the current versions. |
| pypdf 7.4 | The grading image pins 7.3.1. |
| BlockNote 0.58 | It drops the `showPreview` image property the docs editor uses. |
| HeroUI 3.2.9 | Held for a newer `react-aria`; it landed on 2026-12-31, see [that day's updates](dependabot-2026-12-31.md). |
| jsdom 31.3 | With it, 41 tests of one page cannot find buttons that 31.0.1 finds. It runs in tests only. |
| `@rocicorp/zero` 1.13 | Its client, server and base image move together. |
| cryptography 51, duckdb 2, mypy 2, websockets 17, eslint 10, TypeScript 7, mermaid 13 | Major releases, each its own change. |
| anthropic 2, cachetools 8, caio 1, huggingface-hub 2, multidict 7, openai 3, python-dateutil 4, sse-starlette 4, uuid-utils 1 | Major releases of indirect packages. |
| `infra/litellm`, its cutoffs included | It follows LiteLLM's own release and image. |

## Code that had to change

- `conftest.py`: pytest 9.2's private `expression()` returns the tree with its names.
- `docs-diagram.tsx`: DOMPurify 3.5.2 types a returned fragment as possibly null.
- Two nested conditions and one shadowed import that ruff 0.17 reports.
- `test_boundary.py` lists `task_identity`, which it had missed since before this change.

## Checked

- Python: 41,099 tests pass and five fail. The five are four in `test_ge_release_watcher_script.py`
  and `test_a_cancelled_followup_kills_the_script_group`, and each fails on macOS with the old packages too.
- Web: 11,721 tests, types, lint and the production build. Landing, motion and ramp-up: their checks and builds.
- The runtime, control-plane, plugin-run, batch-runner, web and front-door images build.
- The old and new front doors gave the same answers to 12 calls, with no real upstream behind them.
- `test_client_reads_ipv6_no_proxy`, which ADR-0030 requires for a new httpx pin.

## Not checked

- No start on Cloud Run or the production host.
