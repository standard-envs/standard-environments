---
type: dataset
title: "APEX Benchmark Adapter and Conversion Specification"
description: "How the APEX adapter converts APEX-Agents entries into Harbor task directories, how a world reaches the task image, how the loader reads the result, and where conversion failures are recorded."
resource: ".notes/planning/conversion_failures.jsonl"
tags:
  - dataset
  - apex
  - adapter
  - conversion
  - world-data
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - "packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py"
  - "packages/ge-adapter-apex/src/ge_adapter_apex/loader.py"
  - "packages/ge-adapter-apex/src/ge_adapter_apex/task-template/environment/Dockerfile"
  - ".notes/planning/DATASET_HARBOR_INVENTORY_ANSWERS.md"
  - ".notes/tickets/PROGRESS.md"
  - ".notes/planning/conversion_failures.jsonl"
verified:
  by: "claude/judge-error-messages"
  at: "2026-10-10T13:21:53Z"
  details: "ge-verifier 0.4.1 (2026-10-10): the task-template bullet says tests/Dockerfile builds on ge-verifier:0.4.1, the scaffold's DEFAULT_VERIFIER_IMAGE, which test_verifier_environment.py now holds it to (was 0.3.0). Earlier: Wheel packaging (2026-10-05): removed the duplicate force-include of task-template/, which made every wheel build fail; the template ships once through packages. Earlier: Docs folded into okf (2026-10-03): the frontmatter no longer names docs/adr/0001-dataset-conversion-import-boundary.md as a source, deleted with the docs/ tree. Body unchanged. Earlier: OKF sweep (2026-10-02): rewrote the overview, conversion pipeline, world data and failure sections, and added a section on the loader. Claim-by-claim read (2026-10-03): the conversion-failures keys add exception_type, present on 24 of 33 rows. Review fix (2026-10-03, round 4): the loader sentence says a task absent from dataset.toml is still yielded, with no digest."
  method: "ge-verifier 0.4.1 (2026-10-10): read that bullet against packages/ge-adapter-apex/src/ge_adapter_apex/task-template/tests/Dockerfile and test_rendered_verifier_pins_the_approved_judge_executables. The rest of the note was not re-read. Earlier: Built the wheel with uv build --package ge-adapter-apex: before the fix hatchling raised 'A second file is being added to the wheel archive at the same path', after it test_wheel finds each of the 8 template files exactly once; apex suite 37 passed. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): read against packages/ge-adapter-apex adapter.py, loader.py, main.py, and the task-template task.toml, Dockerfile, tests/test.sh, tests/rubric/rubric.toml, plus .notes/planning/conversion_failures.jsonl. Claim-by-claim read (2026-10-03): read every claim against adapter.py, main.py, loader.py and the task template (task.toml, environment/Dockerfile, tests/test.sh, tests/Dockerfile), and the key sets in the conversion failures log. Review fix (2026-10-03, round 4): read it against load_tasks and load_task in loader.py. Earlier: automated-schema-check"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/datasets/harbor-task-shape.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
supersedes: []
covers:
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/adr/0001-dataset-conversion-import-boundary.md"
---

# APEX Benchmark Adapter and Conversion Specification

## Overview and Adapter Role

The APEX adapter (`packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py`) converts the Mercor APEX-Agents benchmark into Harbor task directories. One APEX entry becomes one task directory. `ge_adapter_apex.main` is the CLI (`--output-dir`, `--source-dir`, `--limit`, `--overwrite`, `--task-ids`, `--domains`, `--world-source`, `--world-image-prefix`, `--world-image-tag`, `--judge`, `--dry-run`).

## Conversion Pipeline Details

1. **Source Loading**: `ApexAdapter` reads `tasks_and_rubrics.json` and `world_descriptions.json` from the source directory. Selection is sorted by `task_name`, so task names are stable.
2. **Task Directory Generation**: each task is a copy of `task-template/` with `%%TOKEN%%` placeholders filled in. The wheel ships `task-template/` once, as part of `packages = ["src/ge_adapter_apex"]`; a second `force-include` of it made hatchling refuse the build (`tests/test_wheel.py`). The adapter writes:
   - `instruction.md` from the APEX prompt, plus the deliverable path. A file-producing task must save to `/app/outputs/<gold filename>`; every task writes its answer to `/app/response.md`.
   - `task.toml` with `[agent] timeout_sec` (3600 s for file outputs, 2700 s otherwise), a difficulty derived from the rubric criterion count, APEX provenance in `[metadata]`, and `[verifier] environment_mode = "separate"`. The `artifacts` list names `/app/response.md`, the output file when there is one, and `/logs/agent/trajectory.json`.
   - `tests/rubric/rubric.toml` with one binary `[[criterion]]` per APEX rubric item. Each criterion `id` is the upstream `verifier_id`. The judge defaults to `anthropic/claude-sonnet-4-6`.
   - `tests/test.sh`, which runs `ge-rewardkit /tests --workspace /app --output /logs/verifier/reward.json`, and `tests/Dockerfile`, which builds on `ge-verifier:0.4.3` (the scaffold's `DEFAULT_VERIFIER_IMAGE`, which `test_verifier_environment.py` holds it to).
   - `solution/` from the gold response and gold files.
3. **Environment**: `environment/Dockerfile` starts from `python:3.13-slim`. It installs `unzip`, `ripgrep`, `poppler-utils`, `tmux` and a pinned Python document toolchain (openpyxl, python-docx, python-pptx, pypdf, pandas, odfpy). It does not install MCP servers.
4. **World Data**: 480 tasks reference 33 worlds, so `--world-source` picks how a world reaches the image.
   - `embed` (default) unzips the world into the task's `environment/world/` and the Dockerfile copies it to `/app/workspace/` and `/app/apps/`. This suits subsets.
   - `image` rewrites the Dockerfile to `FROM <prefix><world_id>:<tag>` (default `ge-apex-world-<world_id>:v1`), drops the copies and removes `environment/world/`. The adapter names this the production path.
   Task-specific input files go to `environment/task_files/` in both modes.

## Reading the Converted Corpus

`loader.py` only reads. `load_tasks` yields one `TaskRecord` per directory that holds a `task.toml`. It lists directories, not the manifest, so a task missing from `dataset.toml` still surfaces. It takes criteria from `tests/<dimension>/rubric.toml` and the digest from the task's `dataset.toml` entry when one exists; a task without an entry has no digest, and none is recomputed. Indexing into Postgres is `ge_api.services.ingest`, not this package.

## Conversion Failures (`conversion_failures.jsonl`)

`.notes/planning/conversion_failures.jsonl` is a portfolio-wide log, not an APEX-only quarantine. Each line is one failure category for one dataset, with the keys `failure_category`, `dataset`, `count`, `example_task`, `evidence`, `detail` and `proposed_remedy`, and on most rows `exception_type`. The adapter does not write it. The `apex-agents` rows record post-conversion run problems such as `verifier_produced_no_reward` and `missing_task_path`.
