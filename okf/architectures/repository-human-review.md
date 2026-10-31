---
type: architecture
title: "Repository-declared human preference"
description: "Import and launch bindings, authenticated group reviews and event-driven readiness."
status: draft
sources:
  - resource: "packages/ge-core/src/ge_core/human_review.py"
  - resource: "services/api/src/ge_api/services/human_review_bindings.py"
  - resource: "services/api/src/ge_api/services/human_reviews.py"
  - resource: "services/api/src/ge_api/services/human_review_admission.py"
  - resource: "services/api/src/ge_api/services/human_review_execution.py"
  - resource: "services/api/src/ge_api/services/human_review_reads.py"
  - resource: "services/api/src/ge_api/services/human_review_credentials.py"
  - resource: "services/api/src/ge_api/services/async_owned_work.py"
  - resource: "services/api/src/ge_api/services/machine_measure_roles.py"
  - resource: "services/api/src/ge_api/services/dataset_leaderboard.py"
  - resource: "services/api/src/ge_api/routers/human_reviews.py"
  - resource: "services/api/src/ge_api/db/tables/human_reviews.py"
  - resource: "services/worker/src/ge_worker/human_reviews.py"
covers:
  - "packages/ge-core/src/ge_core/human_review.py"
  - "services/api/src/ge_api/*human_review*"
  - "services/api/src/ge_api/services/human_review*"
  - "services/api/src/ge_api/services/async_owned_work.py"
  - "services/api/src/ge_api/services/machine_measure_roles.py"
  - "services/api/src/ge_api/services/dataset_leaderboard.py"
  - "services/api/src/ge_api/db/tables/human_reviews.py"
  - "services/api/src/ge_api/routers/human_reviews.py"
  - "services/api/migrations/versions/20261030_human_reviews.py"
  - "services/api/migrations/versions/20261031_merge_human_reviews_builder.py"
  - "services/api/migrations/versions/20261101_merge_campaigns_human_reviews.py"
  - "services/api/migrations/versions/20261101_merge_builder_human_reviews.py"
  - "services/worker/src/ge_worker/human_reviews.py"
  - "services/api/tests/test_custom_benchmark_rounds_api.py"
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
Bundle validation receives the captured repository defaults, so a task can explicitly
enable human review without repeating its descriptor. Standalone bundles still need
a complete task-owned descriptor when they explicitly enable review.
Static authoring, task compilation and `ge task validate` defer only unresolved
repository defaults while validating recognized review metadata. Explicit enablement
is retained for later captured-context resolution; malformed settings still fail.
Import, execution, quality preparation and promotion keep strict resolution.

Import stores the raw manifest digest and normalized defaults before any Prompts
cache read. Each imported folder stores its effective review snapshot. Launch binds
the current import while benchmark membership is locked, and copies that context to
`RunGroupTask`; a draft uses its executed digest. Task-owned metadata is indexed
from immutable bundle bytes for direct-upload and canonical-source parity. Legacy
unparsed folders are reread once rather than inheriting an invented old context.
Native revision publication copies the parsed task-owned review metadata alongside
its runtime index, so standalone launch resolves the declarations from that revision.
Ordinary task and draft submissions also capture their machine-result role from the
exact CAS bundle in server-built job configuration. Root-output lineage retains that
capture through verifier-only regrades; a run-group binding takes precedence. Legacy
jobs without a capture retain their existing numeric task-score meaning.
The standalone capture is reserved for server-admitted jobs. Corpus ingestion
strips it from uploaded configuration, and CLI dataset imports use a configuration
allowlist. The role resolver excludes external submissions even if older retained
configuration contains that key; it does not rewrite those historical records.

Community rounds apply the public task and trial filters, including owner-only
exclusion, and use the communal pool. Results retain each captured machine role and
raw reward. Aggregate and leaderboard evidence responses enforce the shared
`task_score` / `execution_integrity` role set. Trial and run machine measures share a
fixed eight-field response model, preserving explicit null values and each surface's
existing solved semantics. Dataset quality averages reward only when
every row has the `task_score` role. Execution-integrity rows remain in role coverage and do not contribute to the
quality mean; legacy rows keep their numeric task-score quality.
`best_reward_summary` supplies Runs reward/solved fields and reward sorting from
authoritative trials whose canonical machine-role expression resolves to `task_score`.
Within each task family, the query prefers counted grades and keeps the legacy fallback
when none count. Reward sorting uses this summary before SQL pagination. The separate
`JobOutcome` projection remains unchanged. Run reads retain per-trial rewards and
machine measures. Integrity-only runs have null quality reward and solved fields; mixed
jobs retain their task-score grades.

One refinement iteration is one group, with one execution per target and task.
The preference path refuses repeated attempts; unrelated benchmarks retain repeat
sampling. A revision or source refresh is authored, committed and imported before
the next group. No current-head lookup changes an earlier group's contract.

A collection waits for intended slots to settle, resolves current executions and
requires compatible task/contract/baseline bytes. Target matching reuses native
configuration mapping, including resolved model aliases and retry ordinals.
Failed or cancelled current jobs are unavailable even when they retained matching
trials and valid review artifacts. This applies to every lane before artifact reads.
The current slot job supplies this status; a successful verifier-only regrade can
still use retained original output and its root lineage. Regrades do not add model
candidates. Missing publication stays pending, while
invalid final evidence remains unavailable coverage. Collections freeze when ready;
per-reviewer presentations persist randomized opaque labels and candidate membership.

`renderer_policy_version()` hashes the static renderer and shared scrubber code policies.
Ready collection versions use the existing text field with a tagged context revision:
`<code-policy>:context:<digest(parent collection ID, sorted trial/job context bindings)>`.
The parent ID permits A-to-B-to-A credential cycles without selecting an old collection.
The digest uses stable source coordinates and opaque certificates, not new sample IDs.
One shared SQL selector chooses the latest code-compatible collection for each group/task;
detail, readiness, history, document checks and worker selection use that collection ID.
Listings read database metadata and do not fetch vault material.

When code policy or available live material changes, explicit preparation creates a new
collection from the same group's frozen trial membership and retained outputs without
launching executions. Every frozen sample must rebuild and its retained raw evidence must
still match. Any missing or refused sample aborts the rebuild, including invalid JSON,
completion or assets; two surviving candidates cannot replace a frozen three-way
comparison. The older collection, presentation mapping and append-only decisions remain
unchanged. The new
row follows both its parent and any pending row in creation order; publishing does not
change a pending row's immutable version. Matching preparation reuses the existing
collection. Concurrent publication rechecks its parent under the group lock and either
reuses the identical revision or refuses a superseded source.

Current runs keep no per-run key copies. Human review resolves current credential
material from the vault.
Review preparation uses each contributing job's canonical live/captured scrubber and
nested auth.json leaves, including original agent artifacts copied into a regrade.
The caller must have trial and job evidence access for every contributor before
preparation reads its credential material. It recertifies metadata, owners, credential
generations and lineage before publication or delivery. Locked checks perform no vault
or artifact I/O. Certificates stay server-private; revealed metadata follows the
[public evidence projection](human-review-artifacts.md). Preparation, contributor
recertification and sample checks use the shared [trial access helpers](../datasets/custom-benchmarks.md),
with full lineage fallback and no retained authorization cache.
Revoked or unavailable material refuses renewal. A changed context for a previously
certified sample must reproduce its document and scrubbed-file hashes. Otherwise
preparation refuses to avoid exposing an older masked value whose material is gone.
Every lane uses this policy. Review renewal never launches replacement trials or rewrites
old rows.

Document reads refuse obsolete-policy HTML; caller-owned history lists saved
outcomes and notes, and export returns the earlier frozen review metadata after
checking current group, evidence access and credential certificates. A legacy collection
with no credential certificate has its cached identity and artifact export withheld until
a safe current-policy rebuild. Categorical history remains available.

Version 1 automatically compares only configurations and tasks captured for one
group launch. It has no path to attach historical executions, combine selections
across launches or inherit a saved comparison into an independent fork.

Host controls save favorite, tied subset, none or skip with authenticated identity,
expected revision and idempotency key. Notes and idempotency keys reject lone Unicode
surrogates during request validation; valid scalar Unicode and existing length limits
remain supported. Candidate membership and outcome shape have DB constraints/triggers; decision revisions are append-only. A presentation accepts
at most 128 revisions. Exact idempotent replays still work at the limit; further saves
return a stable conflict while preserving local notes and all saved history. This is a
per-presentation bound, not a principal-wide storage quota. Legacy presentations above
the limit retain every revision. Reveal/export spools all revisions in keyset pages under
shared read admission, retaining ownership through outer delivery and cancellation.
History reads select only each presentation's latest decision. All saved outcomes
reveal under v1, including skip. Explanations and provenance require reveal.
Documents use authenticated JSON srcdoc handles and the passive renderer policy.
Original/Revised documents containing raster or SVG images require the reviewer to own
every contributing run. Other reviewers receive an explanatory refusal, without a rebuild
loop; text redline, explanations and saved history remain available.
Same-owner image bytes are unchanged.
The group reader prepares the task before opening its presentation. If a display is
refused or its presentation changes, the reader offers Rebuild review display. A successful
rebuild adopts the server's candidate IDs, keeps unsaved notes and records whether an
earlier version revealed identities. The reader blocks documents, explanations and saving
until the rebuild succeeds. A changed saved-decision revision offers GET-only Reload saved
decision. A failed export of an older collection leaves the current display and save path
usable. Closing a reader does not cancel a successful server save; late save, reload or
rebuild completions invalidate readiness without reopening the dialog or restoring private
cache data. A later explicit open fetches authorized current state.
Unavailable credential material produces an error; the reader does not retry
automatically or set a per-item timer.

Current benchmark owner/Edit authority is required to create a personal presentation
or decision. View is read-only. Authorization intersects group, task and every sample
and is rechecked after artifact I/O. Final locks serialize with grant downgrade,
revocation and purge. Unlinking a source leaves copied review history intact;
explicitly authorized parent group deletion cascades its review history.
Archived benchmarks and benchmarks being deleted report read-only capability in
both group and task projections, including for owners and Edit recipients.
An open reader refreshes that capability on review events while preserving its
document, selected candidates and unsaved notes. A save refusal for lost Edit access
refreshes read authority; it closes the reader only if read access is also refused.
Deleting one reviewed task membership cascades only that task's collections and
decisions, so removing a task from a multi-task group leaves its siblings deletable.
The readiness event closes a removed task's reader without clearing sibling history.

Review exports use the same mapped display-score summary as trial and run reads,
including non-`reward` dimensions. Each sample retains its frozen machine role,
all raw reward dimensions and the selected dimension's recorded status.

Prepared displays are immutable shared-CAS objects named by sample rows, with raw,
scrubbed and displayed hashes. No raw run files are copied into a new bucket or
rewritten. Authorized purge makes covered evidence unavailable on future reads.

The review branch retains `d4a7c19e6b52 -> 6e1b9d4a7c25 -> 8f2c6a1d9b43 -> c4e8b2169a03`.
A no-op merge revision `f6a2d984c71b` joins `c4e8b2169a03` and main's
`a93e6b1f2c07`; `d8f4a1c92e63` joins that revision with campaign head
`c7a3e9d15f28`. A further no-op join, `e7b4c9a1026d`, joins `d8f4a1c92e63`
with benchmark-builder proposal-kind head `6d2f0b8e41c3`, preserving every existing
revision and applied history. The additive no-op `a6d31f8e9c42` joins that head
with fork-lineage `b3e8f17a4d26`, preserving both histories and their data.
Runtime expects `a6d31f8e9c42`; source ancestry does
not establish a live migration. Lazy board rebuilding stores the
same raw role coverage and excludes execution integrity from quality aggregates;
it does not change the frozen human-review inputs or decisions.

The public service facade delegates access checks, preparation, personal decisions
and read/export operations to separate modules. Before artifact I/O, preparation
coalesces local callers and takes a database-wide admission reservation. An authorized
follower joins an existing preparation before requesting credential-read capacity,
then checks current access and credentials after the owner finishes. Preparation
and document/evidence reads share a limit of four active operations overall and one
per principal; a preparation also has a 128 MiB retained-input budget per cohort.
The dedicated reservation connection is committed and idle during I/O; no transaction
lock spans a storage read. Reservations survive task/group deletion until the work
drains. Admission reclaims disconnected backend owners, retaining uncertain/redacted
backend identities rather than releasing live ownership. Admission and execution use
the same `complete_owned_work` helper from `async_owned_work.py` and re-export that
name for existing callers. The helper shields owned work, drains it through repeated
cancellation, consumes any completed task exception and then propagates caller
cancellation. Cancellation therefore drains executor work before closing its retained
storage reference, including cancellation while the request session is closing. A
neutral shared contract supplies the artifact
refusal and input limits. Missing required entries are
detected from retained metadata before bulk document reads.
Every resource-limit failure aborts initial preparation or a policy rebuild, leaving
the stored membership unchanged rather than freezing the successful subset.

Document and evidence requests capture the caller's candidate binding and close the
request session before CAS I/O. One admitted worker reads the complete CAS object,
decodes JSON, selects the existing document or evidence envelope and encodes it in
pieces of at most 16 Ki characters per string. The encoded response uses a private
anonymous file in `settings.data_dir/review-delivery`, with a 0700 directory and
0600 file. Its byte count cannot exceed the sample's `prepared_size`; exceeding
that cap returns 409 before response headers, without clipping the output.

After encoding, a fresh transaction rechecks the exact binding, current policy,
reveal requirement and every collection evidence grant. The request session closes
again before delivery. Middleware outside the private-cache middleware retains the
read reservation and spool through actual outer sends, using 64 KiB file reads.
Every outer send shares one 30-second deadline starting at the first admitted send.
Completion, disconnect, timeout and repeated cancellation drain owned workers and
cleanup before releasing admission and closing the spool. The existing JSON
envelopes retain private/no-store, nosniff and a network-denying response CSP.
A busy read fails explicitly before CAS access. Read reservations have no parent
foreign key, so deleting a review cannot release its active budget. These source
rules make no measured latency or throughput claim.

Before a collection exists, group and task reads use the same current-slot
inventory and settlement rule. The group read fetches that inventory once for all
unprepared supported tasks. Missing slots, nonterminal jobs and pending automatic
replacements report `collecting_runs`; settled slots report `awaiting_preparation`.
An unsupported task reports `unsupported`. A ready collection counts persisted
samples; a non-ready collection counts eligible entries in its coverage. The explicit
branches preserve the existing state and count rules, authorization and task row order.
These states follow each task's captured launch contract without per-task polling.

Job finish triggers preparation after its execution transaction. The worker forwards
its existing secret store to the same canonical preparation used by the API.
Ready context revisions are excluded from repair, including when older static pending rows remain.
One existing
housekeeping schedule repairs pending work in bounded batches, ordered by each
pair's last attempt. Selection locks task rows with `SKIP LOCKED`, records
`review_last_attempted_at` for the batch and commits before preparation, so revoked
access or transient failures cannot monopolize the window. This internal timestamp
is separate from frozen inputs, artifacts and decisions. Job/phase/trial publication and review changes increment a separate,
precreated `run_group_review_events` row; they never lock a RunGroup after a Job.
Relevant completed replacement events can revisit an insufficient collection for
their exact group/task; periodic repair continues to exclude terminal insufficiency
and ready frozen collections. The Zero `runGroups.reviewEvents` query requires the
group grant and a derived `run_group_review` grant intersecting every frozen task
and the samples in each task's latest code-compatible collection. The shared current
selector includes bare-policy and context revisions; canonical trial visibility keeps
evidence privacy and purge rules in that sample check. The web invalidates one batched readiness
query on events and clears cached documents/readers on revocation, including a denied
first complete subscription answer; it adds no per-item timer. Publication includes only the
event's group ID and revision, without candidates, model mapping or reviewer data.
The migration's event-source registry covers benchmark ownership, visibility, archive
and deletion state; share edits; group authority; reviewed task membership; collections;
and presentations. Membership or collection deletion updates existing event rows only,
so parent cascades cannot recreate an event row under a deleted group.

Focused unit/API checks do not establish browser, migration, CLI/lane or release
acceptance; record those results separately.
