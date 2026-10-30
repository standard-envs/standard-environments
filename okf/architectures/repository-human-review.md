---
type: architecture
title: "Repository-declared human preference"
description: "Import and launch bindings, authenticated group reviews and event-driven readiness."
status: draft
sources:
  - resource: "packages/ge-core/src/ge_core/human_review.py"
  - resource: "services/api/src/ge_api/services/human_review_bindings.py"
  - resource: "services/api/src/ge_api/services/human_reviews.py"
  - resource: "services/api/src/ge_api/routers/human_reviews.py"
  - resource: "services/api/src/ge_api/db/tables/human_reviews.py"
  - resource: "services/worker/src/ge_worker/human_reviews.py"
covers:
  - "packages/ge-core/src/ge_core/human_review.py"
  - "services/api/src/ge_api/*human_review*"
  - "services/api/src/ge_api/services/human_review*"
  - "services/api/src/ge_api/db/tables/human_reviews.py"
  - "services/api/src/ge_api/routers/human_reviews.py"
  - "services/api/migrations/versions/20261030_human_reviews.py"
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

The shared ge-core resolver validates recognized repository and task declarations.
Whole task descriptors override repository defaults; missing declarations preserve
legacy behavior. The role of a machine result is independent from human preference.
Settings import reads committed data and executes no repository command.

Import stores the raw manifest digest and normalized defaults before any Prompts
cache read. Each imported folder stores its effective review snapshot. Launch binds
the current import while benchmark membership is locked, and copies that context to
`RunGroupTask`; a draft uses its executed digest. Task-owned metadata is indexed
from immutable bundle bytes for direct-upload and canonical-source parity. Legacy
unparsed folders are reread once rather than inheriting an invented old context.
Native revision publication copies the parsed task-owned review metadata alongside
its runtime index, so standalone launch resolves the declarations from that revision.

One refinement iteration is one group, with one execution per target and task.
The preference path refuses repeated attempts; unrelated benchmarks retain repeat
sampling. A revision or source refresh is authored, committed and imported before
the next group. No current-head lookup changes an earlier group's contract.

A collection waits for intended slots to settle, resolves current executions and
requires compatible task/contract/baseline bytes. Target matching reuses native
configuration mapping, including resolved model aliases and retry ordinals.
Regrades do not add model candidates. Missing publication stays pending, while
invalid final evidence remains unavailable coverage. Collections freeze when ready;
per-reviewer presentations persist randomized opaque labels and candidate membership.

`renderer_policy_version` hashes the renderer and shared credential scrubber policy
versions together. When the policy changes, preparation creates a new collection
from the same group's frozen trial membership and retained outputs without launching
executions. It verifies that retained raw evidence still matches. The older
collection, presentation mapping and append-only decisions remain unchanged.
Document reads refuse obsolete-policy HTML; caller-owned history lists saved
outcomes and notes, and export returns the earlier frozen review metadata after
checking current group and evidence access.

Version 1 automatically compares only configurations and tasks captured for one
group launch. It has no path to attach historical executions, combine selections
across launches or inherit a saved comparison into an independent fork.

Host controls save favorite, tied subset, none or skip with authenticated identity,
expected revision and idempotency key. Candidate membership and outcome shape have
DB constraints/triggers; decision revisions are append-only. All saved outcomes
reveal under v1, including skip. Explanations and provenance require reveal.
Documents use authenticated JSON srcdoc handles and the passive renderer policy.

Current benchmark owner/Edit authority is required to create a personal presentation
or decision. View is read-only. Authorization intersects group, task and every sample
and is rechecked after artifact I/O. Final locks serialize with grant downgrade,
revocation and purge. Unlinking a source leaves copied review history intact;
explicitly authorized parent group deletion cascades its review history.

Prepared displays are immutable shared-CAS objects named by sample rows, with raw,
scrubbed and displayed hashes. No raw run files are copied into a new bucket or
rewritten. Authorized purge makes covered evidence unavailable on future reads.

Job finish triggers preparation after its execution transaction. One existing
housekeeping schedule repairs pending work in bounded batches, ordered by each
pair's last attempt. Selection locks task rows with `SKIP LOCKED`, records
`review_last_attempted_at` for the batch and commits before preparation, so revoked
access or transient failures cannot monopolize the window. This internal timestamp
is separate from frozen inputs, artifacts and decisions. Job/phase/trial publication and review changes increment a separate,
precreated `run_group_review_events` row; they never lock a RunGroup after a Job.
The Zero `runGroups.reviewEvents` query uses the existing live group grant. The web
invalidates one batched readiness query on events and clears mounted readers on
revocation; it adds no per-item timer. The committed publication includes only the
event's group ID and revision, without candidates, model mapping or reviewer data.

Focused unit/API checks do not establish browser, migration, CLI/lane or release
acceptance; record those results separately.
