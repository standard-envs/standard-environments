---
type: architecture
title: "The run-analysis evals"
description: "Harbor tasks that grade GE Analyze's run reports on one quality rubric for any benchmark, built from cases whose staged run files stay in the content store."
status: draft
tags: [run-analysis, ge-analyze, evals, rewardkit]
sources:
  - resource: "packages/plugins/run-analysis/ge.toml"
  - resource: "packages/plugins/run-analysis/evals/generator/bundle.toml"
stale_after: "2027-04-01"
related:
  - "okf/architectures/code-review-plugin.md"
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/prompt-workspaces.md"
depends_on: []
# Code only, as for the code-review evals: the prompts and the generated tasks are left out, so a
# prompt edit from the Prompts tab needs no OKF update.
covers:
  - "packages/plugins/run-analysis/ge.toml"
  - "packages/plugins/run-analysis/evals/generator/*.py"
  - "packages/plugins/run-analysis/evals/generator/*.toml"
  - "packages/plugins/run-analysis/evals/generator/rubric/*.py"
  - "packages/plugins/run-analysis/evals/generator/rubric/*.toml"
---

`packages/plugins/run-analysis/evals` measures GE Analyze, the run-analysis plugin's analyze-runs skill. Each task gives the analyst the files the app stages for one recorded run, and judges grade its report on one rubric that does not depend on the benchmark. The repository's `packages/plugins/run-analysis/ge.toml` makes this an eval set of its own, imported beside the code-review evals (`repo-sources.md`). The Prompts tab edits the skill and the brief templates, and the tasks pick the edit up when they are generated again.

## Cases and their inputs

A case is a folder under `evals/generator/cases/<slug>/` holding:

- `case.toml`: the target (run group, round, jobs or comparison), an earlier analysis whose recommendations are staged, and the recorded analysis whose report the oracle replays;
- `inputs.cas.toml`: a pointer to the files the app staged for that target, a layer manifest in the content store, by digest and prefix;
- `scan.json`: what those files hold that the grader needs, namely the hidden judge criteria found in each `reward-details.json`, whether any trial is multi-step, and the integrity digest of a declared input.

`generator/snapshot.py` writes all three. It runs the app's own staging (`stage_plugin_run`) as the principal the app would read the target as, then writes the pointer to the stored manifest. The staged files never enter git. The import fills them in from the content store at `environment/inputs/` (`repo-imports.md`), and the runner pulls them like any bundle's files. For local runs, `snapshot.py` also writes them to the gitignored `cases/<slug>/inputs/`, and `generate.py` copies that folder into each task when it is present. The pipeline digest in `ge.toml` skips these folders, so one commit digests the same everywhere.

## The tasks

`generator/generate.py` writes one task per case under `evals/tasks/<slug>/`, and `tests/test_eval_generator.py::test_the_committed_evals_match_a_fresh_regeneration` fails when the committed tasks differ from a fresh run. The analyst image keeps recorded inputs under `/opt/analysis-eval/inputs`, outside the replaceable skill directory. Instructions and the collect hook use this same path, so Harbor can install a candidate skill without deleting its evidence. The image also retains an untouched skill copy and plugin manifest for the collect hook. Generated Dockerfile comments identify the separate input and untouched-skill paths. The generator deduplicates the shared and plugin build-host lists before writing the allowlist. A case with no recorded report becomes a task without `solution/` or `reference_analysis`; `snapshot.py --analysis` adds the oracle later. `--analysis` naming a failed analysis (no report) still snapshots its target as such a case (`ra-2f4c470b`, whose 152-task group the analyst left unfinished), while a `--report` that recorded none is refused.

After the analyst exits, the collect hook (`collect_report.py`) runs as the analyst user. It starts on the image's own interpreter by path under `-I` (`[agent] python` in `bundle.toml`), and it runs the plugin's `prepare_check` and `check` on that same interpreter, so nothing the analyst left on PATH or in its user site-packages runs in the check. It copies only the files the plugin's `[report]` records into the artifacts, never following a link, and writes `check.json`.

The hook applies the app's report caps, which `generate.py` writes into `order.json` from `ge_core.plugin_exec`. A report past them gets the app's own reason in `check.json`, nothing is copied, and the checks never run. When the plugin's `input_integrity` row covers the case's target (the comparison target, `comparison.json`), `snapshot.py` records the file's digest as `staged_input_digest` takes it before a run. The hook then passes that digest to `check` alone, in the variable the row names. A case may use any target the plugin's manifest lists; a comparison case is snapshotted from its analysis and names it, as the worker does.

## Grading

The grader is a separate Harbor environment built from `tests/` alone, so the hidden criteria never reach the analyst's container. `rubric/finish.py` grades what the hook collected:

- no `check.json` means the hook did not finish, so no reward is written and Harbor counts an error;
- a report that failed the plugin's check scores 0.0 on every dimension with no judge called;
- otherwise Reward Kit runs the judges, which must be agent backends (claude-code, codex, agy or fx), over one workspace holding the report files and, for keyed cases, the hidden criteria the hazards judge uses. Any judge error writes no reward.

The rubric is `rubric/criteria.toml`, one row per criterion. The quality dimensions (analysis, evidence, recommendations, synthesis) carry weights summing to 1, so a report meeting every criterion scores 1.0; each hazard found subtracts its own weight, so a reward can fall below 0. A row's `applies` limits it to cases that stage an earlier analysis, carry hidden criteria, or hold multi-step trials. `generator/score.py` scores recorded analyses locally with the same judges.

The grader image's pins come from the code-review evals' `bundle.toml` (`shared`), including `uv`, the agy builds (`install_agy_py`) and the judges' Codex login (`CODEX_LOGIN_SH`), so both eval sets build the same grader.
