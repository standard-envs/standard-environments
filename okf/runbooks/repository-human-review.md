---
type: runbook
title: "Human preference reviews from a repository"
description: "Declare an HTML revision review, compare one model configuration per task and iterate with frozen run groups."
resource: "packages/ge-core/src/ge_core/human_review.py"
status: draft
related:
  - "okf/architectures/repository-human-review.md"
  - "okf/architectures/human-review-artifacts.md"
---

# Human preference reviews from a repository

A repository can declare an HTML revision review that GE assembles inside a run
group. The person reviewing chooses a favorite, a tied subset, none acceptable or
skip and can save notes. These decisions are separate from machine verifier
results. Every saved choice, including skip, reveals the candidate identities.
Leave without saving to keep the mapping concealed.

This capability requires a GE deployment that recognizes `[review]`; adding a
manifest does not install application code into an older deployment. A completed
Settings import shows the number of supported human-review tasks.

## Declare the review

Keep committed Harbor tasks under your existing `generate.output`. Import reads
these committed files and never executes a generator, snapshot command or renderer.
Add this to `ge.toml`, adjusting the artifact paths and completion values:

```toml
[review]
version = 1
renderer = "html_revision"
machine_result_role = "execution_integrity"

[review.defaults]
version = 1
method = "n_way_preference"
group_by = "task_version"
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
writing quality. Existing machine scores retain their raw values; technical ones
do not enter quality averages or pass rates. Omit the role or use `task_score`
when a machine measure intentionally scores task quality.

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
[renderer contract](../architectures/human-review-artifacts.md) for limits.

## Iterate with groups

1. Import the committed repository and choose the exact task versions.
2. Launch one group with the desired model configurations and one attempt per model.
3. Open **Runs → group → Review outputs** after the executions settle.
4. Inspect Original, Full revised output and Text redline for each candidate;
   save a choice and notes, then open its explanations and provenance.
5. Edit the prompt, skill, brief, source content or run settings.
6. If inputs changed, refresh their snapshots, regenerate and check the tasks,
   publish the repository changes and reimport them.
7. Launch a new group for the next iteration and judge its outputs separately.

Each task has one review in its iteration group. Article and landing tasks stay
separate. Each review needs at least two eligible configurations; failed or missing
outputs appear as coverage, without a quality zero. The current bound is 32
configurations per review, with an explicit error above it. Duplicate configurations
and incompatible task/input versions cannot become separate candidates.
Preparation and document reads share a limit of four active operations overall and
one per principal, with a shared 128 MiB retained-input cap per preparation cohort.
A busy preparation reuses in-flight work or leaves
the current state available; resource limits refuse preparation without dropping
candidates from a saved comparison. Required-file preflight avoids repeated bulk
reads when a declared output has not arrived.
Finish events and batched repair use the same current-display selector and credential
store as API preparation; an already ready context revision is not prepared again.
Busy document reads return an explicit capacity conflict before loading the artifact.
Each read releases its request transaction before storage access and rechecks current
permissions before returning its result.

A displayed presentation freezes its member outputs, ordering, hashes and policy.
Refresh, retries, late artifacts and repository edits cannot replace its candidates.
A new task or configuration iteration belongs in a new group. Task/context history
is copied into the saved review, so unlinking the source does not reinterpret it.
A successful replacement execution can recover an insufficient review for that task;
ready comparisons remain frozen. Explicit task deletion removes that task's review
history through its group membership while retaining sibling tasks.

### Display-policy changes and saved history

The renderer and shared credential scrubber together determine the display-policy
version. When either changes, opening a ready review prepares a new internal display
collection from the same group's frozen trials and retained outputs without
launching executions.
Your earlier presentation and saved decision remain in Earlier reviews. GE refuses
to serve its obsolete HTML, but keeps your outcome and notes available there. A
saved earlier decision can still be exported with its review metadata. History and
export check current access to the group and covered evidence.

Version 1 builds comparisons from the configurations and tasks captured for one
group at launch. It does not attach historical executions, combine candidates from
separate launches, or copy comparisons into an independent fork.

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
Every document, save, reveal and export checks current access to the group and its
covered evidence. Concurrent edits require reloading the saved revision. A network
retry reuses its idempotency key instead of creating duplicate decisions.

Export retains the categorical decision, notes, revisions, revealed identities,
source context, configuration and artifact hashes. Raw machine measures remain
separate and labelled. GE does not turn these choices into numerical writing grades,
pairwise wins or population rankings.
