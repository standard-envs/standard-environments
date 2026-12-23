---
type: dataset
title: "Canonical Harbor Task Shape Specification"
description: "The task directory layout the authoring scaffold writes, and what each part is for."
resource: "packages/ge-cli-core/src/ge_cli_core/harbor/scaffold.py"
tags:
  - dataset
  - harbor-task
  - task-shape
  - docker
  - verifier
  - solution
timestamp: "2026-10-10T13:12:47Z"
status: stable
sources:
  - "packages/ge-cli-core/src/ge_cli_core/harbor/scaffold.py"
  - "cli/example/demo-sheet/task.toml"
verified:
  by: "claude/judge-error-messages"
  at: "2026-10-10T13:11:46Z"
  details: "ge-verifier 0.4.1 (2026-10-10): the tests/ paragraph names the tag the scaffold writes, DEFAULT_VERIFIER_IMAGE, ge-verifier:0.4.1 from 2026-10-10. Earlier: OKF sweep (2026-10-02): rewrote the directory layout, component roles and artifact boundary to the scaffold's real files."
  method: "ge-verifier 0.4.1 (2026-10-10): read that sentence against packages/ge-core/src/ge_core/harbor/scaffold.py (DEFAULT_VERIFIER_IMAGE) and the scaffolded tests/Dockerfile FROM line. The rest of the note was not re-read. Earlier: OKF sweep (2026-10-02): read against ge_core/harbor/scaffold.py, cli/example/demo-sheet and cli/src/ge_cli/main.py. Earlier: Store nothing, layer 2 (SN-U4, 2026-10-02): new section says scaffold_directories lists the scaffold's directories with write_scaffold's path refusals and authoring stores a new task from memory through derive_bundle; read against scaffold.py and authoring.py."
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
  - "packages/ge-cli-core/src/ge_cli_core/harbor/scaffold.py"
supersedes: []
---

# Canonical Harbor Task Shape Specification

## Directory Layout and Filesystem Contract

Every canonical Harbor task directory in `general-environments` adheres to a standardized multi-file layout, ensuring consistent agent evaluation, isolation, and automated verification:

```text
<task>/
├── task.toml            # Task manifest (limits, environment, artifacts, ge profile)
├── instruction.md       # Instruction fed to the agent, starting with the canary line
├── README.md            # Title line with the qualified task name
├── .gitignore
├── environment/         # Empty in the scaffold; the selected image is the world
├── solution/
│   └── solve.sh         # Reference solution (executable)
└── tests/
    ├── criteria.py      # RewardKit criteria
    ├── test.sh          # Runs `ge-rewardkit /tests` (executable)
    └── Dockerfile       # Separate verifier image; absent with --shared-verifier
```

## Component Roles & Invariants

### 1. `task.toml`
The root descriptor for the task. It sets agent and verifier timeouts, the environment image and network mode, `artifacts`, and the `[ge]` profile. A separate verifier is selected by declaring `[verifier.environment]`. See [task-toml.md](../schemas/task-toml.md).

### 2. `instruction.md`
Contains the problem prompt presented to the agent. The scaffold writes only the `harbor-canary` line.
A multi-step task has no root file; each `[[steps]]` entry in `task.toml` needs `steps/<name>/instruction.md` (bundle parsing and `se task validate` require them), the first sorted step stands in as the task's instruction, and the canary check reads a bounded prefix (2 MiB per file, 8 MiB in total, distinct files once) of the instructions Harbor runs (every declared step, else the root file; a step directory `task.toml` does not declare is ignored, and a symlinked `steps/` or step directory is never followed).

### 3. `environment/`
Harbor requires the directory even when `[environment].docker_image` selects a prebuilt image, so the scaffold creates it empty. A task that builds its own world adds a `Dockerfile` here, as `cli/example/demo-sheet/environment/Dockerfile` does.

### 4. `solution/`
Holds `solve.sh`, which onboarding runs to prove the task is solvable and that the verifier scores it. In a multi-step task, `se task validate` and `se push` check each declared step the way Harbor resolves it: `tests/` and `solution/solve.sh` in the step's folder or shared at the task root, and `solve.sh` must hold more than comments. `se task validate` also checks the pinned verifier image of each step that runs its verifier separately, using Harbor's precedence (the step's mode, its environment, then the task's; `step_verifier_separate` in `ge_cli_core/task_layout.py`, which the launch path's `step_verifier_roles` also reads) and the step's `tests/Dockerfile`, else the one at the task root, and that each such step receives files through `artifacts` on the task or step or a verifier collect hook on either. A `verifier` key that is not a table is reported as a failed check.

### 5. `tests/`
Holds the verifier. `test.sh` runs `ge-rewardkit /tests`, which runs `criteria.py` and writes the reward files. A stock Harbor verifier may instead write `/logs/verifier/reward.txt` holding one number, scored as `reward`: Harbor (and so hosted runs, which take its parsed result) reads `reward.json` first, else `reward.txt`, and so do `se task validate`, `se push --trust` and `se run`. `tests/Dockerfile` builds the separate verifier container from the pinned verifier image (the scaffold writes `DEFAULT_VERIFIER_IMAGE`, `ge-verifier:0.4.8` from 2026-12-23, which bakes each CLI judge (codex, claude-code, agy) from its digest-checked `pinned_clis.toml` artifact for the image's architecture, at the minimum the runner holds graders to, so an offline verifier needs no install; it carries RewardKit 0.2.4 at the ge-core pin, pydantic 2.14.4 and pypdf 7.3.1, pins LiteLLM, runs Node 24.22.1 and Pillow 13.0.0, and adds the security repo's `ca-certificates`, and uv 0.13.5 installs its packages at build time and is deleted before the image is finished) and copies `tests/` to `/tests`.

## Artifact Boundary Hand-off

The boundary between the agent and a separate verifier is the top-level `artifacts` list in `task.toml`:
- Only declared sources (e.g. `{ source = "/app/output.txt" }`) are captured upon agent completion.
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

## RewardKit 0.2 and separate verifiers at Harbor 0.24 (2026-10-13)

The 0.24 pin changes three things task authors rely on. The principal approved each
before the pin moved.

- **Each criteria Python file is its own scoring component.** RewardKit 0.2 groups
  criteria by file. The directory-wide `weight`, `[scoring]` and `$checks` keys in
  `reward.toml` are removed. GE's scaffold writes one `criteria.py`, so its tasks score
  as before. The authoring editor reads 0.2's `[[reward]]` and per-file
  `[scoring.<file>]` tables. It checks every `reward.toml` in the task, nested ones
  included, with RewardKit's own `RewardTomlConfig`, so the removed `weight`,
  `[scoring]` and `$checks` forms and any unknown key are refused before a run.
- **Judge TOMLs are validated at discovery.** An unknown key or value fails the task
  before the agent runs, instead of being ignored. The editor refuses the same
  TOMLs first, through RewardKit's `JudgeTomlConfig`.
- **`reward` is a mean (2026-10-28).** The editor refuses writing a `reward.toml` whose
  output named `reward`, or the one unnamed output of `tests/reward.toml` or
  `tests/reward/reward.toml` (RewardKit names a folder's output after it), uses
  `all_pass`, `any_pass`, `required_pass` or `threshold`; a strict measure takes its own name
  (`reward_mean_refusal`, on `write_draft_file` only). Stored tasks and uploaded bundles
  that hold one still read and run, on every lane; their pass@k reads the reward map.
- **A separate verifier's own image wins.** A `docker_image` under
  `[verifier.environment]`, or a `Dockerfile` / `docker-compose.yaml` in `tests/`, now
  takes precedence over the inherited agent image; such a verifier must carry its tests.
  Without either, Harbor reuses the agent environment's definition and uploads
  `tests/`.

A scan of beast's 224,993 corpus tasks found no `reward.toml` using the removed keys,
and no real judge TOML refused by RewardKit 0.2's loader. The 16 refusals were broken
TOML fixtures inside shipped source trees (swe-gen-rust toml-rs, devopsgym tidb,
frontier-swe-v2 flash-fs), which no task grades with. In a 3,000-task sample, 96% build
the verifier from `tests/Dockerfile` (unchanged). dacode and frontier-swe-v2 name their
own grader image and bring their tests, and about 0.3% (metrollm, ainsteinbench) have no
verifier definition and now reuse the agent image.

The scaffold stamps `harbor_version` from `pinned_harbor_version()` in
`ge_cli_core/harbor/pin.py`, which reads the installed Harbor distribution.

## A new task is stored from memory (2026-10-01)

Creating a task no longer writes its scaffold to a temporary directory (SN-U4).
`scaffold.scaffold_directories` lists every directory the scaffold creates, parents
included, and refuses an absolute, empty or `..` path, the same rule `write_task_scaffold`
applies on disk. Authoring stores the scaffold's files and those directory entries
straight from memory through `derive_bundle`, and computes the Harbor digest over the
resulting `ManifestTree`, so the stored manifest and digest equal what `put_dir_layered`
of the written tree would produce.

## Harbor 0.25 and RewardKit 0.2.4 (2026-11-11)

The 0.25 pin brings four upstream rules a task author meets.

- **`all-pass`, `any-pass` and `required-pass` count a criterion as passing only at 1.0.**
  Before, any score above 0 passed. A yes/no criterion is unaffected; a partial-credit
  criterion under one of these aggregations can score lower, and so can a regrade of an
  earlier trial that used one.
- **An agent's built-in web tools follow the task's network policy.** On an offline or
  allowlist task Harbor turns them off unless the launch sets `disable_web_search` itself.
  On an open task they are on, which is new for grok-build: 0.24 turned its web search off
  on every run.
- **Injected skills default to `/runtime/skills`**, where 0.24 used `/harbor/skills`. GE sets
  no `skills_dir`, so a task that reads the old path must name the new one.
- **`harbor lint <task-dir>` checks a task's files statically**: config fields, artifact
  overlaps, Compose privileges and bind mounts, unpinned images and Python dependencies, and
  a verifier that installs or downloads at run time.

At that move the scaffold's `harbor_version` stamp was `0.25.0`. Its generated TOML validates against the
installed `TaskConfig` in the scaffold tests, as at every pin move.
