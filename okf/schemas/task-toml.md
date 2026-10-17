---
type: schema
title: "Schema: Harbor task.toml Specification"
description: "The task.toml the authoring scaffold writes, with its field notes and verifier-mode rules."
resource: "packages/ge-core/src/ge_core/harbor/scaffold.py"
tags:
  - schema
  - task-toml
  - harbor
  - toml-schema
  - verifier-modes
timestamp: "2026-10-10T13:12:47Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/harbor/scaffold.py"
  - "cli/example/demo-sheet/task.toml"
  - "cli/example/demo-mcp/task.toml"
verified:
  by: "claude/judge-error-messages"
  at: "2026-10-10T13:11:46Z"
  details: "ge-verifier 0.4.1 (2026-10-10): Attestation only: DEFAULT_VERIFIER_IMAGE and the verifier README move to ge-verifier:0.4.1; this note names no verifier tag, so no claim here moves. Earlier: OKF sweep (2026-10-02): rewrote the schema, field notes and verifier-mode sections to the toml the scaffold writes; the continue_until_budget section is unchanged. Review fix (2026-10-03): Verifier Modes item 2 says environment_mode under the existing [verifier] table is valid and only a second [verifier] header is a duplicate table. Claim-by-claim read (2026-10-03): the artifacts note says the key precedes the first table header and that Harbor also accepts a path string and the destination, exclude and service keys; the docker_image line says Harbor never uploads tests/ to a separate verifier and names the failure."
  method: "ge-verifier 0.4.1 (2026-10-10): Attestation only: the scaffold.py diff changes only DEFAULT_VERIFIER_IMAGE, which renders into tests/Dockerfile (scaffold.py line 238) and never into task.toml; searched the note for ge-verifier, 0.4.0, 0.3.0 and DEFAULT_VERIFIER_IMAGE and none appear in the body (only in earlier stamps). The body was not otherwise re-read. Earlier: OKF sweep (2026-10-02): read against ge_core/harbor/scaffold.py, cli/example/demo-sheet, demo-mcp, composed-two-mcp task.toml, cli/src/ge_cli/main.py and Harbor's installed task config.py. Review fix (2026-10-03): read it against Harbor VerifierConfig (environment_mode, _validate_mode_env_consistency), scaffold.py and the APEX task template task.toml. Claim-by-claim read (2026-10-03): read every field note and verifier-mode item against scaffold.py _task_toml, Harbor TaskConfig (ArtifactConfig, cpus, memory_mb, storage_mb, VerifierConfig), Harbor trial.py _run_separate_verifier (skip_tests_upload=True) and the comments in cli/example/demo-sheet/task.toml. Earlier: Continue until budget (2026-10-02): new [metadata.ge] continue_until_budget section, read against ge_core/harbor/continuation.task_continuation and continuation_kwargs."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/architectures/two-vm-gcp-batch.md"
depends_on: []
implements:
  - "okf/adrs/adr-0004-two-vm-isolated-execution.md"
supersedes:
  - ".notes/planning/131-harbor-task-shape.md"
---

# Schema: Harbor task.toml Specification

## Specification Overview

`task.toml` holds a task's identity, agent and verifier limits, environment, artifacts and GE profile. `ge_core.harbor.scaffold` renders it for `ge task init`, and Harbor's `TaskConfig` (schema 1.4) parses it. `ge task validate` checks the whole task directory.

## Scaffolded `task.toml`

```toml
schema_version = "1.4"
artifacts = [{ source = "/app/output.txt" }]

[task]
name = "org/name"
version = "1.0.0"
description = ""
authors = []
keywords = []

[metadata]

[verifier]
timeout_sec = 600.0
collect = []

[verifier.env]

[agent]
timeout_sec = 600.0

[environment]
docker_image = "ge-minimal:0.1.0"
network_mode = "public"
build_timeout_sec = 600.0
os = "linux"
mcp_servers = []

[environment.env]

[solution.env]

[ge]
profile_version = "1"
review_state = "draft"

# Harbor builds this separate verifier from tests/.
[verifier.environment]
```

## Field Notes

- `[task].name` is `org/name`, letters, digits, hyphens, underscores and dots, with no `..`.
- `artifacts` is a top-level key and comes before the first table header; written after one, it belongs to that table and is not the task's artifact list. The scaffold writes each entry as `{ source = "/path" }`; Harbor also accepts a plain path string and the optional `destination`, `exclude` and `service` keys (`ArtifactConfig`). A separate verifier grades only these copied files.
- Timeouts are `[agent].timeout_sec`, `[verifier].timeout_sec` and `[environment].build_timeout_sec`, all in seconds.
- Resources are `[environment].cpus`, `memory_mb` and `storage_mb`, set only when needed.
- `[[environment.mcp_servers]]` entries carry `name`, `transport`, `command` and `args` (see `cli/example/demo-mcp/task.toml`).
- `[ge]` carries `profile_version` and `review_state`; vanilla Harbor ignores it.

## Verifier Modes

1. A separate verifier is selected by declaring `[verifier.environment]`; Harbor infers the mode from that table.
2. The scaffold does not write `environment_mode`, because `[verifier.environment]` without it already implies `separate`. Setting `environment_mode = "separate"` as a key in the existing `[verifier]` table is also valid (the APEX task template does), while `shared` together with `[verifier.environment]` is refused. Only a second `[verifier]` header is a TOML duplicate-table error.
3. The separate verifier image comes from `tests/Dockerfile`. Harbor does not upload `tests/` to a separate verifier, so a `docker_image` key under `[verifier.environment]` in place of that build fails grading with a missing `/tests/test.sh` (comment in `cli/example/demo-sheet/task.toml`).
4. `ge task init --shared-verifier` omits `[verifier.environment]` and `tests/Dockerfile`, so grading runs in the agent's container.
5. `--no-network` sets `network_mode = "no-network"` on the verifier environment, or on `[environment]` in shared mode.

## Where task.toml is read and edited in the web app

`GET /tasks/{id}/workspace` returns the stored `task_toml`, `config` (the same file parsed with `tomllib`, as the draft workspace read does) and `verifier_modes`: the mode Harbor resolves for the task and for each `[[steps]]` entry by index, from `harbor.models.task.verifier_mode` (`effective_verifier_modes` in `services/api/src/ge_api/services/task_workspace.py`). Harbor resolves a step's mode as its own `environment_mode`, else `separate` when the step sets a verifier `environment`, else the task-level `[verifier]` resolution. A task-level `environment_mode = "separate"` therefore makes every step without a `[steps.verifier]` mode run a separate verifier. A stored file that no longer parses returns `config: null`, and one the pinned Harbor no longer accepts returns `verifier_modes: null`; the read still succeeds, and the panel shows the raw file. Every authoring `config` in an API response (task and draft workspace reads, preview, compile) sends a TOML date, time or datetime as its ISO text, since JSON has no such type. The task workbench shows the file, each step's own `[steps.verifier]` table and the resolved mode in its task.toml panel. Editing a field there saves the task's next private version through its draft; see "Task Authoring Workbench" in `okf/architectures/ui-lab-consoles.md`.

## GE launch default: `[metadata.ge] continue_until_budget` (2026-10-02)

```toml
[metadata.ge]
continue_until_budget = true   # optional; true or false
```

Whether a launch keeps a supporting agent working until its time budget. Absent,
GE turns it on when `[agent].timeout_sec` is at least 8 h and off otherwise; a user
can still flip it per launch. When `[environment.env]` sets `TASK_BUDGET_SECS`, codex
reads the remaining time from `sandbox-timer remaining`; otherwise its budget is
`[agent].timeout_sec`. Any value other than a boolean refuses the launch.
