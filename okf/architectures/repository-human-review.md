---
type: architecture
title: "Repository-declared human preference"
description: "Import and launch bindings, group reviews, personal decisions and event-driven readiness."
status: draft
sources:
  - resource: "packages/ge-core/src/ge_core/human_review.py"
  - resource: "services/api/src/ge_api/services/human_review_bindings.py"
  - resource: "services/api/src/ge_api/services/human_reviews.py"
  - resource: "services/api/src/ge_api/services/human_review_access.py"
  - resource: "services/api/src/ge_api/services/human_review_reads.py"
  - resource: "services/api/src/ge_api/routers/human_reviews.py"
  - resource: "services/api/src/ge_api/db/tables/human_reviews.py"
  - resource: "services/worker/src/ge_worker/human_reviews.py"
covers:
  - "packages/ge-core/src/ge_core/human_review.py"
  - "services/api/src/ge_api/*human_review*"
  - "services/api/src/ge_api/services/human_review*"
  - "services/api/src/ge_api/db/tables/human_reviews.py"
  - "services/api/src/ge_api/routers/human_reviews.py"
  - "services/api/migrations/versions/20261101_human_reviews.py"
  - "services/worker/src/ge_worker/human_reviews.py"
  - "web/src/components/human-review*"
  - "web/src/data/human-reviews*"
  - "web/src/lib/use-human-review-events*"
related:
  - "okf/architectures/human-review-artifacts.md"
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/runbooks/repository-human-review.md"
---

# Repository-declared human preference

A review document exposes nothing the reader cannot already download from the trial
routes, so scrub parity with those routes is the whole contract.
[Retained human review documents](human-review-artifacts.md) describes the evidence.

## Declaring a review

The shared ge-core resolver validates recognized repository and task declarations.
Whole task descriptors override repository defaults, and missing declarations keep
legacy behavior. Settings import reads committed data and executes no repository
command. Bundle validation receives the captured repository defaults, so a task can
enable human review without repeating its descriptor. A standalone bundle needs a
complete task-owned descriptor when it enables review.

Static authoring, forks, task compilation and `ge task validate` defer only unresolved
repository defaults while validating recognized review metadata. Malformed settings
still fail. Import, quality preparation and promotion resolve strictly. An unchanged
task whose repository defaults left the manifest is read again, so that folder fails as a
fresh one would and the rest of the import carries on.

Import stores the raw manifest digest and normalized defaults before any Prompts
cache read, and each imported folder stores its effective review snapshot. Launch
binds the current import while benchmark membership is locked and copies that context
to `RunGroupTask`; a draft uses its executed digest. Task-owned metadata is indexed
from immutable bundle bytes for direct-upload and canonical-source parity. Native
revision publication copies the parsed metadata beside its runtime index, so
standalone launch resolves the declarations from that revision.

A task that takes its descriptor from repository defaults has them only in a launch
bound to that import. Launched anywhere else, in another benchmark or on its own, it
runs with no review, whether or not it set `human_review_enabled`. A task with its own
descriptor keeps its review everywhere.

The declared `machine_result_role` is captured on `RunGroupTask` and in the review
contract. No score, board or campaign reads it: machine values show as ordinary
numeric rewards, and an export carries them unchanged beside the human decision.

## One group is one iteration

One refinement iteration is one group, with one execution per target and task. A
preference group refuses repeated attempts; other benchmarks keep repeat sampling. A
revision or source refresh is authored, committed and imported before the next group,
and no current-head lookup changes an earlier group's contract. Version 1 compares
only what one launch captured: it cannot attach older executions, combine launches or
inherit a saved comparison into a fork.

## Freezing a comparison

A collection waits for intended slots to settle, resolves current executions and
requires compatible task, contract and Original bytes. Target matching reuses native
configuration mapping, including resolved model aliases and retry ordinals.

Failed or cancelled current jobs are never candidates, even with valid artifacts, in
every lane. A successful verifier-only regrade can use its retained original output,
and regrades add no model candidates. A terminal event can arrive before its files, so
a trial with no sealed `result.json` stays pending. Each job folder ships as one tree, so
once that result is readable a declared output still absent is unavailable coverage with reason
`missing_output`, like any other invalid final evidence, and the other candidates carry
on. Two compatible outputs make a ready collection. Any conflict between candidates
freezes no subset: different Originals, duplicate configurations or ambiguous evidence
record the task as `insufficient_eligible_outputs` with that reason on every slot, so
the panel says why and the sweep stops repeating it until a job event replaces a slot.

There is one collection per group and task, and a ready one is immutable, enforced by
guard triggers on the review tables. A later renderer change affects new collections
only, so a frozen comparison always keeps its documents. Preparation runs its artifact
work outside any lock, then takes the group lock and freezes only if execution
membership has not moved. Two concurrent preparers both finish and settle on the first
committed collection.

## Presentations and decisions

Each reviewer gets one presentation with randomized opaque labels, created under the
group lock so competing opens reuse one mapping. Host controls save favorite, tied
subset, none or skip with authenticated identity, expected revision and idempotency
key. A lone Unicode surrogate in notes is refused at request validation. Candidate
membership and outcome shape have database constraints and triggers, and revisions
are append-only.

Every saved outcome reveals identities under v1, including skip. Leaving without
saving keeps them hidden. Explanations and provenance require a saved decision. A
stale save returns 409 and the reader offers Reload saved decision without discarding
local edits. Closing a reader does not cancel a successful save, and a late save or
reload refreshes readiness without reopening the dialog. A pending export does not
download after the reader closes.

An export carries every saved revision, the frozen identities, the contract and each
sample's raw reward dimensions with the selected dimension's value. A failed dimension
keeps its error and attempts, the same fields the trial rewards route returns.

## Access

Benchmark owner, Edit recipient or operator is required to create a presentation or
decision, through the same `benchmark_access` predicate launches use. A group with no
benchmark is reviewed by its submitter alone. View is read-only. Archived benchmarks and benchmarks being deleted report read-only
in group and task reads, including for owners and Edit recipients.

Every read intersects group, task and every sample of the collection through
`trial_visible_to`, the same predicate as the trial lists. That is narrower than the
download route's `trial_readable_to`, so losing access to one contributing trial
closes the review for that reader. That predicate lets an operator read a purged run, so
reviews also refuse any sample whose job is purged, and a purged run closes the review
for everyone. Review
documents stay in the CAS after that, and after a group delete too, because the
content-store sweep reclaims only purged runs and deleted analyses. An open reader is not
pushed closed when access is revoked; its next request refuses.

A group delete cascades its review history. Removing one task from a group cascades
only that task's collection and decisions, and unlinking a source leaves copied
history intact.

## Reading documents

Each final document is its own CAS object, named by digest columns on the sample row,
which the content-store sweep reads as references through their `digest_check`s. A
route authorizes, closes its session and streams the object, so no read touches the
vault, decodes a whole JSON payload or holds a transaction across storage I/O. See
[Retained human review documents](human-review-artifacts.md) for headers and sandboxing.

## Readiness

Before a collection exists, group and task reads share the current-slot inventory and
settlement rule. Missing slots, nonterminal jobs and pending automatic replacements
report `collecting_runs`, and settled slots report `awaiting_preparation`. A scheduled
replacement is already the slot's current execution, and it keeps `next_attempt_at` after
it runs, so settling reads its job status and never that time. The group
read marks a task with no captured contract `unsupported` and the page leaves it out;
a direct task read of one answers 409. A ready collection counts its samples and a
non-ready one counts eligible coverage entries.

Only the worker prepares, so the API process never reads a run's retained outputs for a
review. Job finish triggers preparation after its execution transaction, and one
housekeeping sweep repairs pending work every minute in bounded batches ordered by each
pair's last attempt. The group reader waits: it shows "Preparing documents" and opens a
task once it is ready. Preparation runs as the group's submitter with their own role, so
an operator's launch of someone else's benchmark prepares, and a group whose submitter
has lost Edit access stops preparing. Selection locks task rows with `SKIP LOCKED` and
commits `review_last_attempted_at` first, so a revoked grant or a transient failure
cannot monopolize the window. A completed replacement can revisit its own insufficient
collection; repair otherwise skips insufficient and ready collections. A preparation
failure never changes a run's outcome.

## Events

`run_group_review_events` is one counter per group, published to Zero as only the group
ID and revision. Recording a preparation, creating a presentation and saving a
decision bump it from application code; the first bump creates the row. There are no
triggers on core tables, so writes to tasks, trials and jobs do not depend on this
feature. The `runGroups.reviewEvents` query uses the existing group grant, and the web
invalidates one batched readiness query when the revision changes, with no per-item
timer. A group with no row simply has no events.

## Not established here

Focused unit and API checks do not establish browser, migration, lane or release
acceptance. Those results are recorded with the change that claims them.
