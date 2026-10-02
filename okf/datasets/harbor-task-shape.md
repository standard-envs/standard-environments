---
type: dataset
title: "Canonical Harbor Task Shape Specification"
description: "Exhaustive structure and filesystem contract for canonical Harbor evaluation tasks."
resource: "docs/spike/a2-sep/task.toml"
tags:
  - dataset
  - harbor-task
  - task-shape
  - docker
  - verifier
  - solution
timestamp: "2026-10-02T19:52:04Z"
status: stable
sources:
  - ".notes/planning/131-harbor-task-shape.md"
  - "docs/spike/a2-pg/task.toml"
  - "docs/spike/a2-sep/task.toml"
  - "docs/spike/a3-mcp/task.toml"
verified:
  by: "store-nothing"
  at: "2026-10-02T19:52:04Z"
  method: "Store nothing, layer 2 (SN-U4, 2026-10-02): new section says scaffold_directories lists the scaffold's directories with write_scaffold's path refusals and authoring stores a new task from memory through derive_bundle; read against scaffold.py and authoring.py."
  details: "Earlier: Pin gate removal (2026-09-30): read against ge_core.harbor.scaffold.build_task_scaffold; test_a_moved_pin_still_scaffolds_a_task red before, green after."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/schemas/task-toml.md"
implements:
  - "okf/schemas/task-toml.md"
covers:
  - "packages/ge-core/src/ge_core/harbor/scaffold.py"
supersedes:
  - ".notes/planning/131-harbor-task-shape.md"
---

# Canonical Harbor Task Shape Specification

## Directory Layout and Filesystem Contract

Every canonical Harbor task directory in `general-environments` adheres to a standardized multi-file layout, ensuring consistent agent evaluation, isolation, and automated verification:

```text
task-<dataset>-<task_id>/
├── task.toml            # Canonical task manifest (resources, timeout, verifier mode)
├── instruction.md       # Natural language task instruction / prompt fed to the agent
├── environment/         # Agent runtime definition & world files
│   ├── Dockerfile       # Container build instructions (or base image reference)
│   └── setup.sh         # Optional environment initialization script
├── solution/            # Reference solution (for baseline verification)
│   └── solve.sh         # Shell script executing gold solution
└── tests/               # Evaluation verifier definition
    ├── Dockerfile       # Grader container definition
    ├── test.sh          # Evaluation harness entrypoint invoking RewardKit
    └── rubric/          # Evaluation rubrics and test assertions
        └── rubric.toml  # Multi-criterion structured scoring rules
```

## Component Roles & Invariants

### 1. `task.toml`
The root descriptor for the task. It specifies CPU and memory allocations, agent timeouts, Docker image references, and the execution mode (`separate` vs `shared`). See full specification in [task-toml.md](../schemas/task-toml.md).

### 2. `instruction.md`
Contains the precise problem prompt presented to the agent. It may include scenario context, file locations, expected output formats, and constraints.
A multi-step task has no root file; each `[[steps]]` entry in `task.toml` needs `steps/<name>/instruction.md` (bundle parsing and `ge validate` require them), the first sorted step stands in as the task's instruction, and the canary check reads a bounded prefix (2 MiB per file, 8 MiB in total, distinct files once) of the instructions Harbor runs (every declared step, else the root file; a step directory `task.toml` does not declare is ignored, and a symlinked `steps/` or step directory is never followed).

### 3. `environment/`
Defines the world container where the agent operates. For two-VM setups, this container runs on Phase 1 (Agent VM) with agent tools and MCP servers.

### 4. `solution/`
Contains reference scripts used during benchmark onboarding to prove that the task is solvable and that the verifier correctly scores a gold submission with reward 1.0.

### 5. `tests/`
Contains the grading harness executed on Phase 2 (Grader VM). It mounts the artifacts exported by the agent environment, executes unit tests, runs LLM judges, and writes `reward.json`.

## Artifact Boundary Hand-off

The boundary between `environment/` and `tests/` is governed strictly by the `artifacts` list declared in `task.toml`:
- Only declared paths (e.g. `/app/output.json`, `/workdir/solution.patch`) are captured upon agent completion.
- Undeclared changes in the agent environment are discarded, guaranteeing that verifiers depend only on explicit outputs.


## Scaffold review for the harness upgrade (2026-09-08)

The reviewed scaffold pin advances from `git+d18be1ce7403` to
`git+72b1ef55bd6b`. Comparing those Harbor revisions shows changes only under
agent implementations and their tests: task models, task templates, verifier
code, and RewardKit are unchanged. GE's generated scaffold remains schema 1.4,
with the same separate/shared verifier layout, artifact declarations, canary,
identity rules, and file modes. The existing scaffold tests validate its TOML
against the installed Harbor TaskConfig; the fail-closed pin check they kept
then was removed on 2026-09-30 (below).


## Scaffold review for the reviewed fork wheel (2026-09-09)

The candidate advances from `git+72b1ef55bd6b` to `git+104d81c8e098`.
Harbor task models, CLI templates, utilities, verifier code, and RewardKit have
no diff between these commits. The changes are agent/LLM credential handling,
Copilot BYOK, their regression tests, and the changelog. The scaffold therefore
keeps schema 1.4 and its existing artifact, identity, and verifier contracts.
The scaffold tests exercise the installed candidate's `TaskConfig`.


## Pin moves no longer gate the scaffold (2026-09-30)

`SUPPORTED_HARBOR_PIN` and the scaffold's pin-stamp check are gone: the scaffold
used to refuse to create tasks whenever `ge-core` declared a Harbor commit other
than the reviewed stamp, which turned every routine pin bump into an outage for
task authoring (principal ruling: pin bumps must not break anything). Task
compatibility is still checked where it is measurable: the scaffold tests validate
the generated TOML against the installed Harbor's `TaskConfig`, and they run in the
pre-push gate of every pin bump. The pin moved from `104d81c8` to `92832cdd`, which
changes only the codex and antigravity-cli agents; task models are unchanged.

## A new task is stored from memory (2026-10-01)

Creating a task no longer writes its scaffold to a temporary directory (SN-U4).
`scaffold.scaffold_directories` lists every directory the scaffold creates, parents
included, and refuses an absolute, empty or `..` path, the same rule `write_scaffold`
applies on disk. Authoring stores the scaffold's files and those directory entries
straight from memory through `derive_bundle`, and computes the Harbor digest over the
resulting `ManifestTree`, so the stored manifest and digest equal what `put_dir_layered`
of the written tree would produce.
