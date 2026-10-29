---
type: architecture
title: "Writing framework evaluations"
description: "Human-preference task semantics, retained revision review, and the source-pinned writing task packages."
resource: "packages/plugins/writing-evals/README.md"
status: draft
tags: [architecture, evaluation, human-preference, writing]
timestamp: "2026-10-28T22:26:10Z"
sources:
  - resource: "packages/ge-core/src/ge_core/evaluation.py"
  - resource: "packages/plugins/writing-evals/README.md"
  - resource: "packages/plugins/eval-authoring/src/plugin/skills/create-evaluation/SKILL.md"
  - resource: "services/api/migrations/versions/20261028_writing_review.py"
  - resource: "services/api/src/ge_api/services/trial_artifact_comments.py"
  - resource: "web/src/lib/rendered-output.ts"
covers:
  - "packages/plugins/writing-evals/**"
  - "packages/plugins/eval-authoring/**"
  - "packages/ge-core/src/ge_core/evaluation.py"
  - "packages/ge-core/src/ge_core/harbor/scoring.py"
  - "packages/ge-core/src/ge_core/harbor/regrade_policy.py"
  - "packages/ge-core/src/ge_core/models/task.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/adapters/gcp_batch_runner.py"
  - "cli/src/ge_cli/_gate.py"
  - "cli/src/ge_cli/_profile.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/tables/tasks.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/db/tables/trial_artifact_comments.py"
  - "services/api/migrations/versions/20261028_writing_review.py"
  - "services/api/migrations/versions/20261028_merge_writing_reward_pages.py"
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/routers/trials.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/custom_benchmark_leaderboard.py"
  - "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - "services/api/src/ge_api/services/evaluation_policy.py"
  - "services/api/src/ge_api/services/gate.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/observability.py"
  - "services/api/src/ge_api/services/regrade.py"
  - "services/api/src/ge_api/services/review.py"
  - "services/api/src/ge_api/services/run_groups.py"
  - "services/api/src/ge_api/services/runs.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "services/api/src/ge_api/services/task_config.py"
  - "services/api/src/ge_api/services/trial_artifact_comments.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/src/ge_api/services/trial_policy.py"
  - "services/api/src/ge_api/services/trial_projection.py"
  - "services/worker/src/ge_worker/ingest.py"
  - "web/src/app/(app)/trials/[id]/trial-review.tsx"
  - "web/src/components/rendered-trial-output.tsx"
  - "web/src/components/task-sections/task-sections.tsx"
  - "web/src/components/trial-outputs.tsx"
  - "web/src/data/analysis-stats.ts"
  - "web/src/data/authoring-client.ts"
  - "web/src/data/client.ts"
  - "web/src/data/dataset-client.ts"
  - "web/src/data/run-observability.ts"
  - "web/src/data/runs-client.ts"
  - "web/src/data/trial-stream.ts"
  - "web/src/data/trial-output-comments.ts"
  - "web/src/lib/evaluation-mode.ts"
  - "web/src/lib/rendered-output.ts"
  - "web/src/modules/verifier-panel/module.tsx"
---

# Writing framework evaluations

## Evaluation mode and quality

Tasks may declare `metadata.ge.evaluation_mode = "human_preference"`. An absent
setting means `scored`, preserving existing tasks; present `metadata` and `metadata.ge`
namespaces must be tables, or ingestion refuses the malformed configuration. Migration `c49a72e8bd10` stores the
mode on the task, restricts it to `scored` or `human_preference`, and prevents updates
with a database trigger. Merge revision `d82f6a19c405` joins that migration with
main's stored-page and reward-map migrations without changing either branch's history. The check constraint uses its exact ORM name through `op.f`. Ingestion carries the mode into launches, retries and result
projections. A draft that changes the stored task's mode is refused.

For human-preference tasks, the CLI and server gate select the root
`output_integrity` reward and require exactly 0 or 1. A missing, errored or other-valued
dimension is not a pass. The verifier must run in the agent phase; launches with
verification disabled are refused. This reward measures whether the required output
is technically valid. No writing rubric or LLM judge writes a quality score. The
`continue` reward controls whether Harbor runs another step; it does not score the edit.

The trial and run projections return `evaluation_mode` and a separate `review_status`.
Run summaries and the human-review panel omit rewards, reward dimensions and criterion
scores from quality views. The authorized detailed trial response still carries raw
reward rows and criterion evidence; it carries Harbor payload only when the trial ACL
does not redact it. A finished, nonfailed candidate with integrity 1 is labeled "Ready
for human review". Integrity 0 is "Output integrity failed"; a missing integrity
result is "Verification unavailable". Other unfinished attempts are "Preparing for
human review"; failed attempts are "Attempt failed".
Across Docker/GKE and Batch, a finished human candidate with explicit `invalid` or
`absent` evidence authority is also "Verification unavailable", even with integrity 1.
Ordinary failures still take precedence; unfinished and legacy unstamped records keep
their prior behavior. Docker's documented `verifier_isolation_unproven` stamp is missing
host proof, not detected artifact tampering. The human panel retains the warning
"Verifier evidence could not be validated." No scored evidence policy changes.
Run and trial projections retain cost, tokens and time. The task Runs row shows review
status, cost and duration and links to the trial. Terminal human-mode rows remain
visible when integrity fails or an attempt fails; cancelled runs also retain finished
human output. Ordinary scored cancellations keep their existing history policy.
Retained artifacts use the usual evidence access rule.

Numeric private leaderboard groups omit human-preference tasks. Custom benchmark run
score denominators count only scored-mode tasks, so an unscored human candidate is not
a zero or a missing numeric grade. Run observability still carries each candidate's
recorded resource measurements. Resource totals must not be read as writing quality,
and the filtered score rows do not include human candidates in their score-cost ratios.

## Retained revision review

Writing tasks retain `original.html`, `revised.html`, `changes.json`, `provenance.json`,
`workflow.json` and role reports. The trial and task workbenches show Original, Revised,
Changes and Comments when they find a complete output bundle. Root and per-step manifests
retain their namespaces on local and stored lanes. Listing metadata names the actual final
executed step, including an early stop. The viewer requires all five sibling files in that
step and verifies provenance against their raw content hashes. A missing final bundle cannot
promote an earlier draft; all historical raw outputs stay accessible. Each change can link to
an anchor in the revision and to a comment. The validated review also shows the
framework's retained stopping reason, including unresolved questions at a round cap.

The browser parses HTML in an inert document, removes active elements and unsafe
attributes, and loads the result in an empty-sandbox iframe. Its content policy blocks
scripts, network access, forms, nested frames and objects. Inline styles, static SVG and
embedded raster images remain available. Generated writing tasks reject every
`srcset` attribute, avoiding alternate network-backed image candidates. The browser does not render truncated HTML;
it directs the reader to download the complete file.

Comments require the same trial evidence access as artifact reads. Each comment stores
the trial, artifact name, archive name when applicable, artifact SHA256 and optional
change ID. The API accepts it only if the complete retained bytes still have that
digest; it also checks a change ID against the retained `changes.json`. Each comment
stays on its stored trial and artifact digest. A later run or regrade does not move it
to a new output.

## Repository import and platform prerequisites

Settings → Repositories already imports committed task folders from a connected
repository's default branch. Prose uses this existing path with root `ge.toml`
pointing to `tasks/writing-article/`; the importer is not changed for this experiment.
The existing scored Code Review example fits the deployed grading/artifact contracts
and does not require an application extension merely to add its task repository.

Prose additionally requires GE's human-preference mode and rendered revision/comments
support described above. The task repo declares that mode and publishes the output
bundle; it does not install those application capabilities. Use a compatible GE
release before importing/running Prose, so technical validity is not read as numeric
writing quality. New experiments that fit deployed contracts need only their task
repo; document a specific scoring or review gap before proposing a platform change.

## Source-pinned task packages

`packages/plugins/writing-evals/` contains twelve generated tasks: a landing-page task
and an article task for each of six pinned writing frameworks. The recipes retain
upstream source commit IDs and selected-file hashes. Image builds fetch the locked
upstream files and refuse a hash mismatch. Source IDs must be single safe path segments;
resolved download targets must stay beneath the source destination, including when
existing directories or files are symlinks. The lock also pins the approved `ce-noslop`
companion for Editorial Skills; it is not a seventh writing framework. The task folders
are named by `ge.toml`; Settings import reads them from the connected repository
revision and does not run the generator.

Framework roles are native Harbor steps within one task. The steps use Harbor's
`min_reward = { continue = 1 }` control. A valid early stop keeps the shorter trial and
records `source_gate_met` or `round_cap`; an invalid handoff records
`invalid_handoff`. Harbor's current grader-only replay requires all declared steps, so
it cannot replay an early-stopped task with a partial step list. The retained output
stays available, and the package does not automatically rerun the model. Source
readiness is the agent's judgment; technical integrity does not determine whether the
writing is ready.

CLI upload and Settings import are separate paths. CLI authoring runs the generator and
its staleness check, validates with `ge task validate <task> --skip-quality`, then
uploads with `ge push`. The skipped LLM authoring-quality check makes that a partial
validation gate. Settings imports the task folders named by the manifest. The reusable
`eval-authoring` plugin documents source selection, task construction, validation,
upload, import and trial inspection.
