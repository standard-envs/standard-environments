---
type: schema
title: "Schema: RewardKit Verifier Output Files (no CTRF report)"
description: "The reward.json, reward-details.json and reward-errors.json files ge-rewardkit writes; no CTRF report is produced."
resource: "packages/ge-criteria/src/ge_criteria/verifier.py"
tags:
  - schema
  - rewardkit
  - evaluation-results
  - verifier-output
timestamp: "2026-10-03T03:46:52Z"
status: stable
sources:
  - "packages/ge-criteria/src/ge_criteria/verifier.py"
  - "packages/ge-criteria/src/ge_criteria/_evidence.py"
  - "images/verifier/README.md"
  - "services/api/tests/test_reward_details.py"
verified:
  - by: "codex/benchmark-step-manifest-review"
    at: "2026-10-12T15:20:00Z"
    details: "Extended stored-manifest ingestion coverage to step-local native rubric descriptions and indexed reasoning."
    method: "Dependency-only: read the output-schema and ingestion paragraphs; the test extends native companion coverage without changing the RewardKit schema."
    status: unknown
  - by: "codex/benchmark-grading-evidence"
    at: "2026-10-12T14:00:00Z"
    details: "Native report tests no longer infer an actual judge model from a task default; RewardKit output is unchanged."
    method: "Dependency-only: searched judge, verifier and reward_details references and read the native adapter diff; the RewardKit writer was not re-verified."
    status: unknown
  - by: "claude/judge-error-messages"
    at: "2026-10-10T13:11:46Z"
    details: "ge-verifier 0.4.1 (2026-10-10): Attestation only: DEFAULT_VERIFIER_IMAGE and the verifier README move to ge-verifier:0.4.1; this note names no verifier tag, so no claim here moves. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; the verifier README's offline example mounts ~/.cache/ge-verifier-example instead of a temp path, and this note names no host path. Earlier: Docs folded into okf (2026-10-03): the opening paragraph now says no ctrf.json file exists in the repository; the two spike artifacts under docs/spike/jobs/ were deleted with the docs/ tree. Earlier: OKF sweep (2026-10-02): rewrote the whole body to the three files ge-rewardkit writes and state that no CTRF report exists; title and description corrected. Review fix (2026-10-03): the reward-details scored example no longer carries a criterion error, an errored example is added, and attempts is listed. Review fix (2026-10-03, round 3): a reward-details value is one detail object or a list when rewards share a dimension name; a list example is added. Review fix (2026-10-03, round 4): the no-CTRF claim is scoped to ge-rewardkit, and the two spike ctrf.json artifacts are named."
    method: "ge-verifier 0.4.1 (2026-10-10): Attestation only: searched the note for ge-verifier, 0.4.0, 0.3.0 and DEFAULT_VERIFIER_IMAGE; none appear in the body (only in earlier stamps). The body was not otherwise re-read. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tmp and logs/verifier: none. Earlier: Docs folded into okf (2026-10-03): ran git ls-files and found no ctrf.json after the deletion. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): read against ge_criteria/verifier.py, rewardkit runner.py, reward.py and models.py, images/verifier/README.md and services/api/tests/test_reward_details.py. Review fix (2026-10-03): read both examples against _score_error, run_reward_resilient and _detail in ge_criteria/verifier.py and rewardkit Reward.to_detail_dict and Score.to_dict. Review fix (2026-10-03, round 3): read it against _output_state and _group_scores in ge_criteria/verifier.py and _detail_items in ge_core/harbor/reward_details.py. Review fix (2026-10-03, round 4): listed docs/spike/jobs/*/*/verifier/ctrf.json and read the writer in ge_criteria/verifier.py. Earlier: automated-schema-check"
    status: pass
stale_after: "2027-08-29"
related:
  - "okf/research/ticket-143-metadata-capture.md"
  - "okf/runbooks/beast-wheel-validation.md"
depends_on: []
implements: []
supersedes: []
---

# Schema: RewardKit Verifier Output Files (no CTRF report)

## Results Model Overview

The `ge-rewardkit` verifier (`packages/ge-criteria/src/ge_criteria/verifier.py`) produces no CTRF (Common Test Report Format) report; the file name is kept because other notes link to it. No `ctrf.json` file exists in the repository; a task whose own pytest verifier writes one (`pytest-json-ctrf`) has it read at ingest as one criterion per test, by the `ctrf.json` row of `VERIFIER_DETAIL_FORMATS` ([run-outcome-classification.md](../architectures/run-outcome-classification.md)). The verifier writes three JSON files next to its `--output` path, by default `/logs/verifier/`:

1. **`reward.json`**: the numeric scores, read by Harbor.
2. **`reward-details.json`**: the per-dimension breakdown that dataset ingest reads.
3. **`reward-errors.json`**: the dimensions that errored.

## `reward.json`

A flat object from reward name to a float. Harbor requires every value to be numeric, so a dimension whose judge failed is omitted rather than written as a score. Since Harbor 0.24, `ge-rewardkit` scores dimensions and root `[[reward]]` aggregates with RewardKit 0.2's own layout (`_layout_output_state` in `verifier.py`), so a task with only root-level criteria files is written as `reward`, as plain RewardKit writes it, and a fully scored run matches `rewardkit.run` exactly.

```json
{ "mean_score": 0.5, "reward": 0.5 }
```

## `reward-details.json`

An object keyed by reward name. A value is one detail object, or a list of the files' details when a dimension did not finish (`_layout_output_state`); ingest accepts both (`detail_leaves` in `packages/ge-core/src/ge_core/harbor/reward_details.py`). Each detail object has `status` (`scored` or `errored`), `criteria`, `kind` (`programmatic`, `llm` or `agent`) and `attempts`; a scored one has `score`, an errored one has `error`. A scored judged reward also carries `judge` (`agent`, `model`), `judge_output` and, when present, `usage` and `judge_logs`.

```json
{
  "mean_score": {
    "status": "scored",
    "score": 0.5,
    "criteria": [
      { "id": "ver_alpha", "name": "states_alpha", "value": 1, "raw": "yes",
        "weight": 1, "description": "States alpha", "reasoning": "kept" },
      { "id": "ver_gamma", "name": "states_gamma", "value": 0, "raw": "no",
        "weight": 1, "description": "States gamma", "reasoning": "missing" }
    ],
    "kind": "agent",
    "judge": { "agent": "codex", "model": "gpt-5.4-mini" },
    "judge_output": "...",
    "attempts": 1
  }
}
```

Since Harbor 0.24 (RewardKit 0.2.1), each criteria Python file or judge TOML is its own scoring component. A dimension with one file is written as that file's detail object, as above. A dimension with several files is a group: `{"kind": "group", "score", "aggregation", "components": [{"name", "weight", "detail"}]}`, where each `detail` is a detail object or another group. `detail_leaves` walks the groups down to the detail objects, and ingest, the attempt-outcome score reason and run-analysis metrics all read their criteria under the dimension; the group's own score and weights are not stored per criterion. The test fixture `packages/ge-core/tests/fixtures/rewardkit_0_2/grouped-reward-details.json` is real `rewardkit.run` output.

Ingest (`parse_reward_details`) keys each criterion by its `id`. Harbor's RewardKit 0.1.8 writes `id` only when a criterion sets one and always writes `name`, so a criterion without an `id` is stored under its `name` and one with neither is skipped.

For `team-harness`, several programmatic checks may share a name because only
their first argument appears in the label. Ingest and historical repair keep
each occurrence and its weight. For checks without an explicit ID, the first
uses the name, then later occurrences use `#2`, `#3` and so on, skipping keys
the dimension already declares. Explicit IDs keep their original values.
The occurrence key distinguishes rows within a dimension. The label stays
in `criterion_name`. Calibration joins a stored point directly to its human
grade by grade ID, trial, criterion ID and score. A repeated name does not
give the later occurrence an independent human grade.
Other harnesses keep the first name-only occurrence.

A programmatic criterion whose agent artifact is missing is written with `value: 0` and `raw: false`. So is one whose artifact is a symbolic link, resolves outside the workspace, sits under `tests/reference` or is not a regular file (`resolve_artifact` in `_sheets.py`, rules in `_evidence.py`). `resolve_artifact` opens the verified file once through `_evidence.open_regular` (`O_NOFOLLOW` + `fstat` `S_ISREG` anchored via `dir_fd` from `root`, shared with `verifier._probe_file`) and passes that open `OpenedArtifact` (streaming bytes via `stream()`, or chunk-copying verified files into a `0700` `tempfile.TemporaryDirectory(prefix="ge-criteria-")` in the OS/`TMPDIR` temp folder removed on exit for `.xls` conversion, PDF rasterization, and SQLite/DuckDB queries) to each reader so path swaps cannot hijack reads (STA-147). For HTML/MHT/CSS `.xls` conversions in programmatic spreadsheet criteria, `<stem>_files` companion staging reuses the pinned workspace `root_fd` and refuses symlinks, non-regular entries, MHT companions, nested MHT payloads, MHT MIME part paths or converter folder creations and file writes outside the temp conversion folder (`os.makedirs`/`open` write guards under `_offline_xls2xlsx_factory`, plus decoded preflight checks), and external or escaping HTML/CSS resource URLs before and during conversion (`_sheets._stage_xls_companions`, `_should_inspect_staged_file`, `_validate_mht_payload`, `_validate_staged_xls_tree`, `_offline_xls2xlsx_factory`; `RefusedArtifact` subclasses `MissingArtifact`, so any refused resource or write records `value: 0` and `raw: false`).

A criterion that carries an `error` fails its whole dimension (`_score_error`): the dimension is written as `errored`, never as `scored`, and is left out of `reward.json`.

```json
{
  "mean_score": {
    "status": "errored",
    "kind": "agent",
    "error": "1 criterion error(s); first: LLM judge timed out after 900 seconds",
    "criteria": [
      { "id": "ver_alpha", "name": "states_alpha", "value": 1, "raw": "yes",
        "weight": 1, "description": "States alpha", "reasoning": "kept" },
      { "id": "ver_gamma", "name": "states_gamma", "value": 0, "raw": null,
        "weight": 1, "description": "States gamma",
        "error": "LLM judge timed out after 900 seconds" }
    ],
    "attempts": 3
  }
}
```

Two rewards named `correctness` produce a list under that key, while `reward.json` holds one collapsed number for it:

```json
{
  "correctness": [
    { "score": 1.0, "kind": "programmatic", "status": "scored", "attempts": 1,
      "criteria": [{ "name": "file_exists", "value": 1, "raw": true, "weight": 1 }] },
    { "score": 0.0, "kind": "programmatic", "status": "scored", "attempts": 1,
      "criteria": [{ "name": "row_count", "value": 0, "raw": false, "weight": 1 }] }
  ]
}
```

A criterion entry may also carry `negate` or `optional`. A grouped reward has `kind: "group"` with `aggregation` and `components`.

## `reward-errors.json`

An object keyed by dimension name, with `status` (`errored`), `kind` (the judge kind, `aggregate`, `pending` or `verifier`), `error` and `attempts`. Each criteria file still runs on its own: one that fails errors its dimension, its `error` names the file, and sibling dimensions are still scored. It is `{}` when every dimension scored. A reward that depends on an errored dimension is recorded as `aggregate` with zero attempts.

## Ingest

The API reads `reward-details.json` per criterion, keeping each exact `id` and its outcome. `services/api/tests/test_reward_details.py` holds the accepted shape. All three files are scrubbed of credential values before they are written.
