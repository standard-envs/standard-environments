---
type: schema
title: "Schema: Harbor task.toml Specification"
description: "The task.toml the authoring scaffold writes, with its field notes and verifier-mode rules."
resource: "packages/ge-cli-core/src/ge_cli_core/harbor/scaffold.py"
tags:
  - schema
  - task-toml
  - harbor
  - toml-schema
  - verifier-modes
timestamp: "2026-10-10T13:12:47Z"
status: stable
sources:
  - "packages/ge-cli-core/src/ge_cli_core/harbor/scaffold.py"
  - "packages/ge-cli-core/src/ge_cli_core/human_review.py"
  - "packages/ge-core/src/ge_core/harbor/compose_networks.py"
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "packages/ge-core/src/ge_core/harbor/authoring.py"
  - "packages/ge-core/src/ge_core/live/task_log.py"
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
supersedes: []
---

# Schema: Harbor task.toml Specification

## Specification Overview

`task.toml` holds a task's identity, agent and verifier limits, environment, artifacts and GE profile. `ge_cli_core.harbor.scaffold` renders it for `se task init`, and Harbor's `TaskConfig` (schema 1.4) parses it. `se task validate` checks the whole task directory.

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

- Harbor reads `[task].name` as `org/name`, with both components starting with a letter
  or digit and otherwise using letters, digits, hyphens, underscores and dots. It
  disallows `..`. Authenticated uploads also accept a single name in that syntax
  and qualify it in the stored copy using the [personal task org](../architectures/task-orgs.md).
- `artifacts` is a top-level key and comes before the first table header; written after one, it belongs to that table and is not the task's artifact list. The scaffold writes each entry as `{ source = "/path" }`; Harbor also accepts a plain path string and the optional `destination`, `exclude` and `service` keys (`ArtifactConfig`). A separate verifier grades only these copied files. On every Docker run GE's local runner launches (it sets `auto_mounting`), the agent's `/logs/artifacts` is a host bind mount, so since the 2026-11-12 pin an entry whose copy would be written inside it, a `destination` under `logs/artifacts` or a `service` entry whose `source` is under `/logs/artifacts`, is recorded `failed` in the collection manifest and a separate verifier is not sent it; a link swapped into that mount while Harbor reads an entry skips it with a warning, a host read fault (a full disk, an I/O error) fails the trial, and a Windows host sends a separate verifier no entry from the mount ([harbor-fork-chain.md](../architectures/harbor-fork-chain.md)). A folder entry outside that mount keeps its relative symlinks that end inside the same entry; the others are dropped and counted by reason in the row's `dropped_links` ([pin history](../architectures/harbor-fork-pin-history.md)).
- Timeouts are `[agent].timeout_sec`, `[verifier].timeout_sec` and `[environment].build_timeout_sec`, all in seconds.
- Resources are `[environment].cpus`, `memory_mb` and `storage_mb`, set only when needed. On gcpbatch they also size the phase VM and its boot disk, which a launch's `machine_type` or `disk_gb` can raise but never lower ([two-vm-gcp-batch.md](../architectures/two-vm-gcp-batch.md)). `[environment].pin_cpus = true` (off when unset) pins the main service to `cpus` whole cores on Docker and Podman. Under a host-wide lock, Harbor picks the cores the fewest running containers hold, so `nproc` counts the limit and not the host. Other providers ignore it, and `/proc/cpuinfo` and `/proc/meminfo` still show the host ([harbor-fork-chain.md](../architectures/harbor-fork-chain.md)).
- `[[environment.mcp_servers]]` entries carry `name`, `transport`, `command` and `args` (see `cli/example/demo-mcp/task.toml`).
- `[ge]` carries `profile_version` and `review_state`; vanilla Harbor ignores it.

## Verifier Modes

1. A separate verifier is selected by declaring `[verifier.environment]`; Harbor infers the mode from that table.
2. The scaffold does not write `environment_mode`, because `[verifier.environment]` without it already implies `separate`. Setting `environment_mode = "separate"` as a key in the existing `[verifier]` table is also valid (the APEX task template does), while `shared` together with `[verifier.environment]` is refused. Only a second `[verifier]` header is a TOML duplicate-table error.
3. The separate verifier image comes from `tests/Dockerfile`. Harbor does not upload `tests/` to a separate verifier, so a `docker_image` key under `[verifier.environment]` in place of that build fails grading with a missing `/tests/test.sh` (comment in `cli/example/demo-sheet/task.toml`).
4. `se task init --shared-verifier` omits `[verifier.environment]` and `tests/Dockerfile`, so grading runs in the agent's container.
5. `--no-network` sets `network_mode = "no-network"` on the verifier environment, or on `[environment]` in shared mode.

## Where task.toml is read and edited in the web app

`GET /tasks/{id}/workspace` returns the stored `task_toml`, `config` (the same file parsed with `tomllib`, as the draft workspace read does) and `verifier_modes`: the mode Harbor resolves for the task and for each `[[steps]]` entry by index, from `harbor.models.task.verifier_mode` (`effective_verifier_modes` in `services/api/src/ge_api/services/task_workspace.py`). Harbor resolves a step's mode as its own `environment_mode`, else `separate` when the step sets a verifier `environment`, else the task-level `[verifier]` resolution. A task-level `environment_mode = "separate"` therefore makes every step without a `[steps.verifier]` mode run a separate verifier. A stored file that no longer parses returns `config: null`, and one the pinned Harbor no longer accepts returns `verifier_modes: null`; the read still succeeds, and the panel shows the raw file. The read's `live_log` is the log the file names, or null (see "Live log" below). Every authoring `config` in an API response (task and draft workspace reads, preview, compile) sends a TOML date, time or datetime as its ISO text, since JSON has no such type. The task workbench shows the file, each step's own `[steps.verifier]` table and the resolved mode in its task.toml panel. Editing a field there saves the task's next private version through its draft; see "Task Authoring Workbench" in `okf/architectures/ui-lab-consoles.md`.

## Continue until budget: `[metadata.ge] continue_until_budget` (2026-10-02)

```toml
[metadata.ge]
continue_until_budget = true   # optional; true or false
```

Whether a supporting agent keeps working on this task until its time budget. Absent
or `false`, the task runs one turn, however long `[agent].timeout_sec` is. Until
2026-11-12 an absent key turned it on for a task allowing 8 h or more; production then
held 1,090 current tasks that continued on codex that way and 35 that state `true`
(34 `proximal-evals`, one `dev-admin` fork). This
file is the only place it is set: no launch, round completion or campaign can turn
it on or off (2026-11-12). When `[environment.env]` sets `TASK_BUDGET_SECS`, codex
reads the remaining time from `sandbox-timer remaining`; otherwise its budget is
`[agent].timeout_sec`. Any value other than a boolean refuses the launch.

## Live log: `[metadata.ge] live_log` (2026-12-24)

```toml
[metadata.ge]
live_log = "agent/team.log"   # optional; a folder and a file in the trial's own folder
```

Names the one file in the trial's own folder that the task's runs show live, in place of the
agent's own output, and that the task page and the trial page show once the run has ended
([What a team run shows](../architectures/ui-lab-consoles.md#what-a-team-run-shows-and-the-file-each-view-reads)). `agent/` is what the container writes in `/logs/agent`; another folder, such as
`live/combined.log`, is for a program that starts the containers and writes beside it
([ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md)). `task_live_log`
(`packages/ge-core/src/ge_core/live/task_log.py`) reads it, for the live publisher and for the
workspace read alike. When a Harbor trial config omits `agent.name` or sets it to `null` and names a
structurally valid `module:Class` `agent.import_path`, `TrialWatcher` also checks
`read_task_live_log` on the absolute `task.path` and publishes the declared log with
`agent_name="unknown"`, requiring no extra author step and never importing or broadcasting
`import_path`. The value is one folder and one file. Each name is letters, digits, `-` and
`_`, with single dots inside it, and starts with a letter or digit (`LOG_FILE_NAME`); `verifier/` is
left out. Any other value names nothing: a named agent's run shows its own output, while an
import-path-only run reports the live trial configuration as unavailable, and neither
`se task validate` nor a launch refuses the task. A task with `[[steps]]` can carry the key, but its
runs show no live log.

The page reads a line as `time  source  kind  text` (`web/src/components/live-log.tsx`): a line that
opens with a time, or with `--:--:--`, starts an entry, and the next word is its source. A date may
stand before the time. Every other line belongs to the entry above it. A log with no times is shown
line by line, with no filter.

## Privileged agent environment: `[metadata.ge] privileged_environment` (2026-11-09)

```toml
[metadata.ge]
privileged_environment = true   # optional; true or false, default false

[environment]
network_mode = "public"         # required with the opt-in
```

```yaml
# environment/docker-compose.yaml
services:
  main:
    environment:
      DOCKER_HOST: tcp://docker:2375
    depends_on:
      docker:
        condition: service_healthy
  docker:
    image: docker:29.9.2-dind@sha256:9e79b879b177fbd72c34376a3dd3d91747da5db49e1f560f76aea59561471977
    privileged: true
    environment:
      DOCKER_TLS_CERTDIR: ""
    healthcheck:
      test: ["CMD", "docker", "info"]
      interval: 2s
      retries: 60
```

A task opts its own agent environment into `privileged: true` services, for example a
Docker-in-Docker daemon the agent builds and runs containers on: give that service
`privileged: true` in `environment/docker-compose.yaml`, set the flag, and keep the agent
network public, as above. At launch, [agent privilege approval](../architectures/run-submission.md)
also applies on Docker, GKE and GCP Batch. Sysbox alone skips that approval. The in-app guide's "Docker inside a task" section
(`services/api/src/ge_api/docs_seed/task-format.json`) says the same for task authors. Only the boolean
`privileged` key and `runtime: sysbox-runc` open, only in `environment/docker-compose.yaml`; cgroup, stack limits,
devices, capabilities, host paths and the Docker socket stay refused, and a tests folder
keeps its own policy. The opt-in needs a wholly public agent network: with any allowlist, no-network, or
non-empty `blocked_hosts` phase the task is refused, because a privileged service can change the egress
firewall. Any value other than a boolean is refused. Import, run admission, sizing and
environment start apply the same rule (`privileged_environment_unlocked` in
`ge_core/harbor/compose_networks.py`). A `privileged: true` service holds host authority
over its VM, the grader on that VM included, so its scores are only as trustworthy as its
agent; see TM-27 in `okf/architectures/security-threat-model.md`.

A root or per-step separate verifier may use `privileged: true` or `cgroup: host` only
when its exact task version is accepted by review or has an owner-trust receipt.
Docker, including GKE workers, and GCP Batch check this at launch. Uploads can store
the task version before approval. Remove both settings from a web draft to pass its
pre-review gate, or use an accepted or owner-trusted committed version to keep them.

Harbor 0.25 lets a task list paths in a `.harborignore` that its own checksum and lint skip.
The platform's path check on a task tree (`compose_networks`, at import, admission and start)
does not apply those exclusions: a stored tree has no host path to match them on, so a path
the task ignores is still checked.

### Sysbox form (preferred)

```yaml
# environment/docker-compose.yaml: the docker service of the example above
services:
  docker:
    image: docker:29.9.2-dind@sha256:9e79b879b177fbd72c34376a3dd3d91747da5db49e1f560f76aea59561471977
    runtime: sysbox-runc   # in place of privileged: true
    environment:
      DOCKER_TLS_CERTDIR: ""
```

Any service of the opted-in environment, typically the Docker-in-Docker one, may set `runtime: sysbox-runc` instead of `privileged: true`
(the opt-in and the public network are still required). Sysbox maps the container's root to
an unprivileged host user and exposes no host devices, so it is the safer form and the
preferred one. Only the exact, case-sensitive string `sysbox-runc` opens: any other runtime,
a list or a boolean is refused (`runtime on service ... may only be sysbox-runc`), and
`runtime` stays refused without the opt-in and in a verifier's services. Measured on a
`batch-debian-12-official` VM (Debian 12, kernel 6.1, Docker 29.9.2, Sysbox CE 0.7.1 plus
`fuse3`, 2026-11-10): a Sysbox container saw 16 device nodes and no host disk, and `mount`
was refused, where a privileged container saw 145 devices and the host disk; Docker-in-Docker
on Sysbox built and ran an image, and an inner `--privileged` container still saw 16 devices
and no host disk. The environment needs a host with Sysbox; on a host without it the
environment fails to start. On the GCP Batch lane bake the dataset's boot image with
`scripts/bake_batch_boot_image.py --sysbox` (`fuse3` and Sysbox CE 0.7.1, pinned by sha256,
installed before the images pull; Sysbox containers fail to start without `fuse3`, since
Debian 12 ships FUSE 2) and map that image to the dataset's org in
`GE_GCPBATCH__DATASET_BOOT_IMAGES` (`datasets` in `infra/gcpbatch`'s tfvars).

## Human review declaration

`ge_cli_core.human_review` defines the closed, immutable v1 declaration, shared validator and resolver.
Authoring compilation and static draft gate seeding explicitly defer only the missing-descriptor check for `human_review_enabled = true` while repository defaults are unavailable; types, inline descriptors and conflicting opt-outs are still validated.
These static authoring operations preserve declarations without selecting an import or materializing its defaults, including on fork drafts.
Import, upload, execution, quality preparation and promotion remain strict: without a captured repository context or complete inline descriptor, explicit enablement still fails there.
An instruction edit or passing static draft check therefore does not establish that an uncontextualized quality check or finalization can run.
Parsing a repository manifest retains `[review]` as typed settings while unrelated root keys retain the existing ignore behavior.
These declarations establish contract validation; they do not themselves enable hosted review, run agents, read artifacts or save decisions.

The repository wrapper requires `version = 1`, `renderer = "html_revision"` and a complete `[review.defaults]` descriptor.
Its optional `machine_result_role` is `task_score` by default or explicitly `execution_integrity`.
A complete `[metadata.human_review]` replaces the entire repository descriptor; partial overrides, unknown descriptor/wrapper keys and unsupported values fail validation.
Without a declaration the resolver returns no human review capability.

The descriptor requires these exact v1 policy fields: `version = 1`, `method = "n_way_preference"`, `candidates = "selected_trials"`, `min_candidates = 2` and `reveal = "after_selection"`.
`group_by` is optional: `"task"` (the default) or the earlier spelling `"task_version"`; either way a review compares every version of the task, and the field never separates two launches.
It also requires `artifact_root`, `original`, `revised`, `changes`, `provenance`, `completion`, `completion_field` and `completion_values`.
`artifact_root` is a canonical absolute container directory; the five file paths are canonical relative POSIX paths, each bounded to 1,024 characters and containing only letters, digits, underscores, dots, hyphens and separators.
Traversal, empty/dot components, trailing or repeated separators, shell/URL syntax, aliases and file-directory collisions are rejected; paths remain data rather than host filesystem access.
`completion_field` names one top-level JSON key using a letter/underscore followed by letters, digits, underscores or hyphens, at most 128 characters.
`completion_values` contains 1–16 distinct nonempty strings of at most 128 characters without control characters.
Artifact existence, retained-tree links, finality, provenance and rendering safety require the artifact reader's separate validation.

`[metadata.ge] human_review_enabled = false` explicitly disables repository inheritance and conflicts with a task descriptor.
An explicit `true` requires a descriptor supplied by the task or repository; all nonboolean values fail.
`[metadata.ge] machine_result_role` overrides the repository role independently, including for opted-out tasks; unrelated GE metadata remains untouched.
Human preference alone never changes the default machine role to execution integrity.
Recognized metadata is validated even without repository defaults.

The effective contract serializes renderer, descriptor, result role and their task/repository/default origins into detached JSON and canonical SHA-256 identity.
Its frozen models and immutable completion markers permit historical snapshots without consulting a later mutable repository manifest.

## Host kernel floor (`[metadata.ge] host_kernel_min`)

A task requiring a newer Linux host kernel (for example Landlock ABI >= 6 on `6.12+` for `isolate`) declares `[metadata.ge] host_kernel_min = "MAJOR.MINOR"` (`"6.12"`). Only strict two-component `MAJOR.MINOR` ASCII-digit strings above `"0.0"` (within Python's integer parsing limits) are accepted (`parse_kernel_version` / `parse_host_kernel_min` in `ge_core/gcp_batch/shape.py`); any non-string, missing/extra version component, suffix, `"0.0"`, or unparseable component raises `InvalidHostKernelMin`. Bundle import (`parse_bundle` -> `BundleError` checked explicitly before `validate_task_compose`, syntax-only), single and run-group GCP Batch admission (`sandbox.py` -> `JobSubmissionRefused`), and Batch runner shape derivation (`_derived_shape` -> `GcpBatchRefused`) all fail closed on malformed declarations, and admission/launch refuse when no `GcpBatchSettings.kernel_boot_images` entry is `>=` the requested `(major, minor)` tuple.
