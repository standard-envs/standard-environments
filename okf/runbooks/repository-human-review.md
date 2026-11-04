---
type: runbook
title: "Human preference reviews from a repository"
description: "Declare an HTML revision review and compare every run of a task across the benchmark's run groups, in rounds."
resource: "packages/ge-core/src/ge_core/human_review.py"
status: draft
related:
  - "okf/architectures/repository-human-review.md"
  - "okf/architectures/human-review-artifacts.md"
---

# Human preference reviews from a repository

A repository can declare an HTML revision review that GE assembles from every run of
every version of a task across the benchmark's run groups. The person reviewing chooses a favorite, a tied subset, none acceptable or
skip and can save notes. These decisions are separate from machine verifier
results. Every saved choice, including skip, reveals the candidate identities.
Leave without saving to keep the mapping concealed.

This capability requires a GE deployment that recognizes `[review]`; adding a
manifest does not install application code into an older deployment. A completed
Settings import shows the number of supported human-review tasks.

## Declare the review

Keep committed Harbor tasks under your existing `generate.output`. Import reads
these committed files and never executes a generator, snapshot command or renderer.
Add this to the repository's manifest, adjusting the artifact paths and completion values. A repository still on `ge.toml` adds it there: a new `se.toml` beside it would be read instead, without the rest of the file.

```toml
[review]
version = 1
renderer = "html_revision"
machine_result_role = "execution_integrity"

[review.defaults]
version = 1
method = "n_way_preference"
group_by = "task"
candidates = "selected_trials"
min_candidates = 2
reveal = "after_selection"
artifact_root = "/logs/artifacts/revision/output"
original = "original.html"
revised = "revised.html"
changes = "changes.json"
provenance = "provenance.json"
completion = "workflow.json"
completion_field = "completion_reason"
completion_values = ["completed"]
```

Use `execution_integrity` when the verifier checks output validity rather than
writing quality, and omit the role or use `task_score` when a machine measure
intentionally scores task quality. The role is captured with the run group and its
review contract only: no score, board or campaign reads it, so machine results show
as ordinary numeric rewards either way.

A complete `[metadata.human_review]` in `task.toml` overrides the entire defaults
object. The same task descriptor works for direct uploads and CLI-authored tasks.
`[metadata.ge] machine_result_role` overrides the repository role, and
`human_review_enabled = false` explicitly opts a task out. Direct uploads and
standalone published revisions carry their machine-result role in task metadata;
repository defaults belong to the captured import. Native publication preserves
task-owned declarations when it creates the next immutable task version. An opt-out together
with a task descriptor is rejected. Unknown recognized fields and unsafe paths
fail validation rather than silently changing the review.
An imported task can set `human_review_enabled = true` and inherit its captured
repository defaults. A standalone task that explicitly enables review needs its own
complete descriptor.

The task writes the declared complete original, revision, explanations, provenance
and completion file under its collected Harbor artifact directory. The viewer
uses recorded execution order and collection mappings to find the final output.
HTML is sanitized and placed in a script-free sandbox. Passive layout, charts and
supported images survive; removed or unsupported content is disclosed. External
resources must already be captured into the retained output. See the
[renderer contract](../architectures/human-review-artifacts.md).

## Iterate with groups

1. Import the committed repository and choose the exact task versions.
2. Launch each model with one attempt, together or in separate launches; every run
   group on the benchmark that ran the task joins its review, except that a group
   with private credentials or a draft revision compares only with its owner's own
   such groups.
3. Once two runs have usable outputs, pick **Review task outputs** in the ⋯ menu of any
   graded run of the task, on the benchmark's Runs list or the Runs page. Runs still
   going do not hold the review.
4. Inspect Original, Full revised output and Redline for each candidate (Redline is the
   revised page with added text in green and removed text struck through in red);
   save a choice and notes, then open its explanations and provenance.
5. Edit the prompt, skill, brief, source content or run settings.
6. If inputs changed, refresh their snapshots, regenerate and check the tasks,
   publish the repository changes and reimport them. A changed task is a new task
   version; its runs join the same review, and the reader's version selector shows
   any set of versions, such as v2 against v8.

Each task has one review across its versions per benchmark and deployment (a local
worker's
groups review apart from production's), built in rounds. A run that finishes after a
round is ready with a new usable output starts the next round with every usable
output, and the run menu opens the newest round; earlier rounds keep their decisions. A
failed or unusable late run only adds to the current round's coverage. Article and landing
tasks stay separate. A round needs at least two eligible outputs; failed or missing
outputs appear as coverage, without a quality zero. The same model from two groups is
two blind candidates, each labeled with the task version it ran. A run whose captured
review settings render differently from the newest launch's, or an earlier draft
revision of a version, is left out as `contract_changed`; `group_by` (`task`, or the
earlier `task_version`) is not compared, nor whether a setting came from the task or the
repository defaults. Deleting a task version deletes every round holding one of its runs,
and its other versions get a new round.
Originals must match within a version, and across versions each candidate shows its
own. A saved decision records the versions shown. Outside a benchmark, a review covers the
launching user's own groups.
Only the worker prepares: a job's finish event first, then the one-minute repair sweep,
which takes only tasks with a job finished since their last preparation, a retry
decision settled since then, a launch joining a scope that already has a round, or an
output still being published. Every read checks current permissions first and releases its
database transaction before storage access.

A displayed presentation freezes its member outputs, ordering, hashes and policy.
Refresh, retries, late artifacts and repository edits cannot replace the candidates of
a round already shown; they start the next round. Task/context history is copied into
the saved review, so unlinking the source does not reinterpret it. Deleting the
benchmark removes its review history; deleting a task version removes every round holding
one of its runs, whichever version that round renders under, and every decision saved on
those rounds: the owner's and, on a shared benchmark, its Edit recipients'. A fork is its
own task, so its rounds stay.

A renderer change affects new rounds only, so a frozen round keeps its documents.

## Snapshot refresh example

Prose supplies `scripts/refresh-snapshots.sh`. Run it in the repository between
iterations after a deployed article or landing page changes. It captures the pages,
embeds supported assets and regenerates task files. Its optional `--pr` publishes
a draft PR; unchanged page content creates no PR. Review and merge that repository
change, then reimport before launching the next group. Follow that repository's
README for its source checkout and private draft-access credential arguments.

A different evaluation can use its own authoring script. GE imports its committed
results through the same protocol; no application feature is needed for each script.

## Saved choices and access

The owner and current benchmark Edit recipients can record their own decisions;
View recipients inspect execution evidence without creating a personal review.
Archived benchmarks and benchmarks being deleted expose read-only controls for all
reviewers, including the owner and Edit recipients.
Each save includes its `presentation_id`, expected revision and idempotency key.
Every document, save, reveal and export checks current access to the entry group, the
benchmark and every covered run. Concurrent edits require reloading the saved revision. A network
retry reuses its idempotency key instead of creating duplicate decisions.

Export retains the categorical decision, notes, revisions, revealed identities,
source context, configuration and artifact hashes. Raw machine measures stay
separate from the choice. GE does not turn these choices into numerical writing grades,
pairwise wins or population rankings.
