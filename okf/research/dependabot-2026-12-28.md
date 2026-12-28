---
type: research
title: "LiteLLM 1.112.9 and dependency alerts, 2026-12-28"
description: "LiteLLM 1.109.0 to 1.112.9 in both Python locks and the gateway image, orjson replaced by meteorjson, setup-node 7.2.0, and the old and new gateways compared for breaking changes. Four alerts stay open on pillow and diskcache."
tags: [security, dependencies, dependabot, litellm]
status: draft
sources:
  - id: dependabot-alerts
    resource: "https://github.com/standard-envs/standard-environments/security/dependabot"
  - id: litellm-releases
    resource: "https://github.com/BerriAI/litellm/releases"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
  - id: python-lock
    resource: "uv.lock"
  - id: litellm-lock
    resource: "infra/litellm/uv.lock"
  - id: gateway-image
    resource: "images/litellm-proxy/Dockerfile"
generated:
  by: "claude/fix-litellm-and-security-bumps-2026-12-28"
  at: "2026-12-28T14:40:00Z"
---

# LiteLLM 1.112.9 and dependency alerts, 2026-12-28

## What changed

| Item | From | To | Closes |
| --- | --- | --- | --- |
| `litellm`, both Python locks and the gateway image | 1.109.0 | 1.112.9 | Upstream advisories that GitHub's alert list does not carry |
| `orjson`, both Python locks | 3.12.0 | removed, `meteorjson` 3.13.0 in its place | 8 Dependabot alerts |
| `actions/setup-node`, five uses | 7.1.0 | 7.2.0 | Dependabot PR 4251 |
| `task_identity.py` and `test_team_gateway_routes.py` | | rewritten checks, same behavior | Code scanning alerts 72 and 66 |

`meteorjson` is Trail of Bits' fork of orjson. Its `orjson` extra answers `import orjson`, which
dspy, langsmith and langgraph-sdk use, and `exclude-dependencies` keeps orjson itself out of the
root lock. LiteLLM uses `meteorjson` directly since 1.112.5, so the image's stand-in is deleted.
The runtime, control-plane and batch-runner images now install the lock's export with
`--no-deps`: pip read dspy's and langsmith's own metadata, looked for orjson again and refused
it for having no hash, so none of the three would have built.

LiteLLM 1.112.9 was 10 days old. Its proxy extra pins `litellm-enterprise`, `litellm-proxy` and
`litellm-proxy-extras` exactly, so each has its own cutoff in `infra/litellm/pyproject.toml`.
Dave approved all four on 2026-12-28. `litellm-proxy` is one optional Rust server binary, which
the gateway does not run.

## Breaking-change check

The old and new production images ran side by side, each with the production config, callbacks
and memory limit, a Postgres that listens only on a socket, and a mock provider.

- **Calls.** 57 ordinary management and inference calls returned the same status on both. 42 were
  identical. The other 15 differ in the wording of two bad-JSON errors, the `user-agent` version,
  a `provider` field added to streamed chat chunks, and `event:` lines added to streamed Responses.
- **Refusals on `/v1/messages`.** A refused model now answers in Anthropic's error layout, without
  `error.code` and `error.param`. Nothing in this repository reads either.
- **Claude Code headers.** All 12 `anthropic-beta` values sent reached the provider on both.
- **Database.** 41 migrations take the schema from 225 to 266. They add columns and tables, drop two
  tables upstream calls unused, and leave the spend-log table alone. The upgraded gateway was live in
  14 seconds. The old image then started on the upgraded database and served the same calls.
- **Names.** Every LiteLLM name this repository imports exists in 1.112.9, and none it uses was removed.
- **Prices.** LiteLLM now bundles Carbon at a price Google ended on 2026-11-30, so
  `ge_core/live/cost.py` keeps its own Google rows ahead of the bundled list.
- **Tests.** 7,278 tests in the files that touch LiteLLM, orjson or task identity pass.

The new gateway costs more to run. Over five 45-second rounds at 40 calls at once on one CPU it
served about 15% fewer requests per second (45 against 53) and settled at 1.27 GiB of
its 2 GiB, against 1.17 GiB. Neither version returned an error.

`USE_V2_MIGRATION_RESOLVER=false` stays: without it 1.112.9 exits at startup on a socket-only database.

## Left open

| Package | Alerts | Why |
| --- | --- | --- |
| pillow 13.0.0 | 3 | No fixed release. |

diskcache's alert closed the same day with 5.6.4 ([package-updates-2026-12-28](package-updates-2026-12-28.md)).

## Not run

- No Terraform plan or apply, and no start on Cloud Run or against the production database.
- `ge-verifier` is not rebuilt, so the published image keeps the LiteLLM it was built with until
  its next version.
