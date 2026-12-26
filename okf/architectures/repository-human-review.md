---
type: architecture
title: "Repository-declared human preference"
description: "Import and launch bindings, benchmark-wide task reviews in rounds, personal decisions and event-driven readiness."
status: draft
sources:
  - resource: "packages/ge-cli-core/src/ge_cli_core/human_review.py"
  - resource: "services/api/src/ge_api/services/human_review_bindings.py"
  - resource: "services/api/src/ge_api/services/human_reviews.py"
  - resource: "services/api/src/ge_api/services/human_review_access.py"
  - resource: "services/api/src/ge_api/services/human_review_capture.py"
  - resource: "services/api/src/ge_api/services/human_review_requests.py"
  - resource: "services/api/src/ge_api/services/human_review_reads.py"
  - resource: "services/api/src/ge_api/routers/human_reviews.py"
  - resource: "services/api/src/ge_api/db/tables/human_reviews.py"
  - resource: "services/worker/src/ge_worker/human_reviews.py"
covers:
  - "packages/ge-cli-core/src/ge_cli_core/human_review.py"
  - "services/api/src/ge_api/*human_review*"
  - "services/api/src/ge_api/services/human_review*"
  - "services/api/src/ge_api/db/tables/human_reviews.py"
  - "services/api/src/ge_api/routers/human_reviews.py"
  - "services/api/migrations/versions/20261101_human_reviews.py"
  - "services/api/migrations/versions/20261101_review_across_groups.py"
  - "services/api/migrations/versions/20261216_human_review_capture.py"
  - "services/worker/src/ge_worker/human_reviews.py"
  - "web/src/components/human-review*"
  - "web/src/components/run-delete.tsx"
  - "web/src/data/human-reviews*"
  - "web/src/lib/use-human-review-events*"
  - "web/src/lib/document-redline*"
  - "web/src/lib/text-diff*"
  - "web/src/lib/human-preference*"
  - "web/src/components/trial-human-preference*"
  - "web/src/components/preference-or-reward*"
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

Static authoring, forks, task compilation and `se task validate` defer only unresolved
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
contract. The trial page and per-run reward cells read it (see Reading results). No
board, Analyze view, campaign or run total reads it: there machine values show as
ordinary numeric rewards, and an export carries them unchanged beside the human decision.

## One review per task across its versions and run groups

A review covers every version of one task (versions share its org and name) and every
review-declared run group that ran any of them on the same benchmark (outside a
benchmark, the launching user's own groups). A group is
one launch of one or more models, and models launched separately are compared across
their groups, so any finished run of the task opens the same review (see Opening a review). A group the benchmark's shares hide (`private_group`: private
credentials or a draft task revision) stays out of the shared comparison, which its
collaborators read. It is compared only with the same owner's private groups on that
benchmark. Groups compare only within the deployment that launched them
(`run_groups.deployment`, set at launch and backfilled from each group's jobs), since one
worker reads only its own estate's buckets: a local worker's groups on a benchmark form
their own review beside production's. The column has no default, so a group the old API
writes between the migration and the deploy stays NULL and `launch_deployment` reads its
first job's stack, the same choice as the backfill. `ge-ingest retag-deployment` first
stamps each such NULL group with that stack, then moves job rows but never this column,
so a cutover keeps every scope key and its saved decisions; the worker that owns the
retagged jobs prepares those scopes. The migration truncates the derived rounds for the
worker to rebuild. It first locks `human_review_presentations` and refuses to run if any
presentation exists. A review the old API saves mid-migration therefore either stops the
migration or waits and then fails visibly; it is never truncated unseen. The later
migration that keys rounds by task name (`c5f2a8e91d36`) keeps every round and decision:
it fills `task_org` and `task_name` from each round's task, renumbers rounds per task in
creation order, and clears `review_prepared_at` so the sweep prepares each task's
cross-version round. Until the deploy, the old API's preparations fail on the new columns
and leave their groups due. A preference
group still refuses
repeated attempts; a group
with more than one attempt is left out. A revision or source refresh is authored,
committed and imported, which makes a new task version; its runs join the same review.

## Rounds

Collections are keyed by `scope_key` (`benchmark:<id>`, `benchmark:<id>:owner:<id>`
for private groups, or `owner:<id>`, each ending `:deployment:<name>`), task
(`task_org`, `task_name`) and `round_number`; a round's `task_id` is the version the
newest launch ran, whose contract it renders under. Inventory reads every in-scope
group's current slots for every version of the task in one query, with no cap. A read
takes the task's newest round, or the round named by `collection_id`. A slot is final
once its job is terminal and no automatic retry decision is pending; running slots do
not hold the review. `inventory_digest` hashes the final slots, their trials, each
running slot's id and the newest launch's contract digest, so a launch that joins the
scope or changes its review settings moves it, while a running slot's own progress
does not. A
pass whose inventory has not moved writes nothing and bumps no event. Besides a finish,
the inventory moves when a retry decision settles a slot or a launch joins the scope.
Files can arrive without a row changing. The sweep selects a comparison when any
round has `artifacts_pending`. The recorder checks the newest round for an unchanged
inventory and skips rendering when that round has no pending files.

Before a task's first ready round there is one working row whose state, coverage and
digests move in place. Once a round is ready, a different set of eligible runs becomes
the next round. When only coverage or pending outputs change, the newest round updates
its coverage, `inventory_digest`, `artifacts_pending` and `intended_count`, and its
samples stay frozen. The guard trigger allows exactly those columns to change on a
ready row.
Readers and opens use the newest round, and earlier rounds keep their presentations
and decisions.

Failed or cancelled current jobs are never candidates, even with valid artifacts, in
every lane. A successful verifier-only regrade can use its retained original output,
and regrades add no model candidates. A terminal event can arrive before its files, so
a trial with no sealed `result.json` stays pending. Each job folder ships as one tree, so
once that result is readable a declared output still absent is unavailable coverage with reason
`missing_output`. A problem with one run's own evidence leaves only that run out:
`ambiguous_execution` (checked against the task digest its own launch ran; since
2026-11-27 a slot's regrade on a newer version is checked by the regraded trial's
`task_digest`, the version whose agent output it copies; a grader-only regrade, whose
Batch job stores no `agents`, is matched through the run that left the trial it grades
(`_regraded_agent`), on every lane,
`test_a_slot_regraded_on_a_newer_version_still_compares[worker_local|gcpbatch]`),
`not_visible`, or `contract_changed` when its captured settings render differently from
the newest launch's, or when it ran an earlier draft revision of a version whose newest
launch ran a later one, so a round never mixes two revisions of one draft. Settings compare by `comparison_digest`, which leaves out
`group_by`, so the earlier `task_version` spelling and the current `task` compare as one,
and `origin` and `machine_result_role_origin`, so a version that moved its review between
the task and the repository defaults still compares; the role itself still counts.
Originals must match within one version (one executed task digest): a mismatch there
freezes nothing and records `original_mismatch` on every slot. Across versions each
candidate keeps its own Original and redline. The same model from two groups is two
candidates.

Each ready round is immutable, enforced by guard triggers on the review tables. A
later renderer change affects new rounds only. Preparation runs its artifact work
outside any lock, then takes a transaction-scoped advisory lock on the scope and task
and records only if the inventory has not moved. Two concurrent preparers both finish
and settle on the first committed row. Before that scope lock, a preparation, an open
and a save each hold the task family's review key (`review_family_key`, the task's org
and name) shared. In a benchmark's scope, private or shared, they then hold the
benchmark's review key (`review_benchmark_key`) shared. Writers never wait on each other
for these keys. An archive or a deletion holds one of them exclusively, so it waits for
the writers or makes them wait (see below).

The database-free preparation tests (`test_human_review_preparation.py`) hold how a slot is matched to its
output: a first attempt runs the slot's target entry (the only one when its job has one, as a team job does)
and a retry the first, a regrade with no stored agents
takes its agent from the regraded run, and a regrade on a newer version compares the version its regraded
trial ran. They hold the reason each unavailable slot records and which reasons make the cohort wait, that a
launch under other settings or a replaced revision stays out as `contract_changed`, that Originals are
compared per executed version, and what each stored document set and sample row holds. They check that the
receipt-count read names the receipt column and every job of the cohort, but do not prove that SQL runs, the
visibility read or that a storage write survives a failure.

## Presentations and decisions

Each reviewer gets one presentation per round with randomized opaque labels, created
under the scope's advisory lock so competing opens from any group reuse one mapping.
Each candidate carries the task version it ran (`task_id`, `version`); that is task-level
and names no model. The reader's version selector shows any set of versions, every one
by default, and never hides the last shown version. A save records the versions shown
(`shown_task_ids`; every version in the round when the field is omitted). It refuses
with 409 a pick from a version it says was hidden, and a shown version outside the
round.
Saves take the same lock before reading the newest round, and an export reads the
round its reveal check read, so a round committed meanwhile is never exported. Host controls save favorite, tied
subset, none or skip with authenticated identity, expected revision and idempotency
key. A retry with the same body and key replays from the round it saved on, before any
newest-round check, so a lost response stays a success after a newer round is current.
A lone Unicode surrogate in notes is refused at request validation. Candidate
membership and outcome shape have database constraints and triggers, and revisions
are append-only.

Every saved outcome reveals identities under v1, including skip. Leaving without
saving keeps them hidden. Explanations and provenance require a saved decision. A
stale save returns 409 and the reader offers Reload saved decision without discarding
local edits. Reload goes through open, so it returns this reviewer's presentation. When
a review event shows a newer round, the reader disables saving and offers Open round N,
which opens that round and its candidates. Export passes the round the reader holds
(`collection_id`, limited to the scope and task), so a decision on an earlier round
still exports; without it, export reads the newest round. Closing a reader does not cancel a successful save, and a late save or
reload refreshes readiness without reopening the dialog. A pending export does not
download after the reader closes.

An export carries every saved revision with its shown versions, the round's task org
and name, the frozen identities, the contract and each sample's version and raw reward
dimensions with the selected dimension's value. A failed dimension
keeps its error and attempts, the same fields the trial rewards route returns.
On every lane, an export leaves out the contract, its digest and the task's digest
(each is null) when the reader cannot open the task version they came from.

## Access

Benchmark owner, Edit recipient or operator is required to create a presentation or
decision, through the same `benchmark_access` predicate launches use. A group with no
benchmark is reviewed by its submitter alone. View is read-only. Archived benchmarks and benchmarks being deleted report read-only
in run and task reads, including for owners and Edit recipients.

Every read intersects the entry group, task and every sample of the round through
`trial_visible_to`, the same predicate as the trial lists. That is narrower than the
download route's `trial_readable_to`, so losing access to one contributing trial
closes the review for that reader. That predicate lets an operator read a purged run, so
reviews also refuse any sample whose job is purged, and a purged run closes the review
for everyone: its reads refuse with `review evidence is unavailable`, which the run menu
shows. Nothing prepares the
task again until another run on it finishes. Review documents stay in the CAS after that, and after a group delete too, because the
content-store sweep reclaims only purged runs and deleted analyses. An open reader is not
pushed closed when access is revoked; its next request refuses.

### Deletion

Deleting the benchmark cascades its review history. Each sample's `slot_id` cascades from
its slot, and the trigger `human_review_round_gone` deletes the whole round when any of
its samples goes, since a frozen round can no longer show what it froze. So deleting a
task version takes every round holding one of its runs, whichever version the round
renders under, other versions' candidates and saved decisions included.

Before removing pins, `task_deletion.remove_version` records the scopes where the
version had a review snapshot. It marks the remaining reviewed versions of that
family due in those scopes. A surviving group can also change scope when it loses
its last draft binding or the first job used to infer a missing launch deployment.
For each reviewed family still in a group that moved, the reset includes both the
old and new scope, even if the removed pin had no review snapshot. The reset skips
missing scope keys and clears `review_prepared_at` and `review_claim_token` on
matching pins with a review snapshot. Each reset emits `owner_due_reset`, even
for a stamp that was already null. Draft deletion uses the same version removal.

Deleting a run group with its version or benchmark takes its rounds the same way.
Unlinking a source leaves copied history intact.

Each deletion, and an archive, holds its review keys exclusively before it locks any row
its cascade reaches or sets a read-only flag (STA-900).

- Version removal, for a task or a draft, takes the family key of each version it
  removes, sorted, in `task_deletion.lock_versions` right after the task identities.
  A task removal takes one family key. Every published version of a draft has the
  draft's org and name, so a draft removal takes one family key, or none when the draft
  has no published version.
- A benchmark's archive (`custom_benchmarks.archive_custom_benchmark`) takes the
  benchmark's one review key (`lock_benchmark_reviews`) after an unlocked Edit check
  (`load_owned` without a row lock) and before it locks the benchmark row, and holds it
  until `archived_at` commits.
- A benchmark deletion's start takes that key after its preview's task identities and an
  unlocked delete check (`_deletable(..., lock=False)`, the same D1/D8 rule from a fresh
  read), and before it locks the benchmark row (`benchmark_deletion.delete_benchmark`).
  It holds the key until purge admission commits `deletion_started_at`
  (`owned_run_deletion.delete_owned_runs`). That commit releases the key, so the final
  deletion transaction takes it again, after the same unlocked check, before it re-locks
  the benchmark.
- One key covers the benchmark however many tasks it has. The review rows its deletion
  reaches belong to the benchmark's groups and rounds, and only writers in the
  benchmark's own scopes touch those.

A writer that asks for a key while an archive or a deletion holds it waits for the rest
of that transaction instead of deadlocking with its cascade. For version removal that
is any writer of a removed family, in any scope. For a benchmark's archive or deletion
it is a writer in that benchmark's private or shared scopes; writers in other scopes do
not wait for it, even writers of the same tasks. An archive or a deletion that asks
second waits for the writer to commit or roll back, so the writer's rows commit before
the read-only flag does; a later cascade then removes whatever of them it reaches.

A writer checks write access before it waits: `_authorize(..., write=True)` refuses
with 403 "this benchmark is read-only" when the benchmark is archived or its deletion has
started, and with 403 "benchmark Edit access is required to record your review" when the
caller has no Edit access to the benchmark. After all its keys, a writer in a
benchmark's scope runs a benchmark state recheck (`_recheck_benchmark_state`, at the end
of `_lock_scope`). In one statement it reads the benchmark's `archived_at` and
`deletion_started_at` and the caller's Edit access (`benchmark_access(principal,
edit=True)`) again as columns. It refuses with the read-only 403 if either flag is set,
and otherwise with the Edit 403 if Edit access is gone, the order `_authorize` checks
them in. A benchmark row that is already deleted passes the recheck and is left to the
writer's later checks. An owner-scope writer reads nothing: its write access is that it
launched the group, which does not change. After the wait the writer also runs its other
checks against what the deletion left, including the final read below, which authorizes
again for reading only. It commits only if every one passes. The outcomes below are
examples, not a complete list of what a waiting writer can get.

Both flags are set only under that key, so a writer whose recheck passed commits before
either flag commits, and a writer that waited reads the committed flag. A caller the
unlocked check refuses (no Edit access for an archive, D1/D8 for a deletion, or a gone
benchmark) takes no key, so it holds off no writer; the locked read after the key checks
again. A writer and an archive or deletion on different versions keep the behavior each
version had.

A benchmark's owner is fixed when it is created, so a caller's Edit access changes only
through a grant's upsert (`grant_benchmark`, where View lowers an Edit share) or a
share's removal (`remove_benchmark_share`). Both go through
`benchmark_sharing.require_grant_change`, which checks the share manager from an
unlocked read, then takes the benchmark's review key exclusively, then the
`prompt-source` lock shared and the benchmark row `FOR SHARE`, and checks again. The key
comes before the row because an archive holds the key while it asks for the row. A
writer that holds the key first commits before the grant change does; one that asks
after the change took the key waits, and its recheck refuses it with the Edit 403. A
caller the unlocked check refuses takes no key. Two grant changes on one benchmark wait
for each other on the key.

Seen in the STA-900 replays (synthetic data on a local database):

- An open on a group the deletion kept committed.
- Before the benchmark state recheck was added, an open that waited behind a benchmark
  deletion committed after that deletion archived the benchmark because runs remained.
  This was an open; no save was replayed there.
- With the recheck, the same open waited on the benchmark key, then was refused with 403
  "this benchmark is read-only" and left no review rows.
- A preparation refused with 409 "execution membership changed during preparation;
  prepare again" because the deletion changed its inventory.
- A preparation whose group lost the task refused with 409 "this launch has no captured
  human-review contract".
- An open that found no ready round returned 409 "this comparison is still being
  prepared".
- An open whose event bump met another family's deletion holding the same group waited
  for that deletion, then committed.
- Before archive and deletion start took the benchmark key, an open that passed its
  recheck committed after `archived_at`, or `deletion_started_at` with its purge audit,
  had committed.
- With the key, an open, a save or a preparation that held it first made the archive or
  deletion start wait on it before any row lock, and its rows committed before the flag.
  One that started after the transition held the key waited on it, then raised
  `HumanReviewReadOnly` "this benchmark is read-only" and left no rows. Opens did the
  same in private scopes.
- An archive that rolled back, or a deletion start refused because its preview no
  longer consumed, let the waiting open commit, with no flag or purge audit left. An
  open that rolled back let the waiting archive commit, with no review rows.
- An open on another benchmark with the same task committed while an archive held the
  first benchmark's key.
- An open that passed its write check before a deletion started, then reached its keys
  while the final transaction held the key, waited and was refused read-only.
- Before the Edit recheck and the share key, an editor's open waited on the benchmark key
  behind an archive while the owner lowered the editor's share to View without waiting.
  The archive rolled back, and the open committed on the Edit access it had before the
  wait.
- With them, an editor's open or save that held the key first made the View downgrade
  wait on the key before any row lock, and its rows committed before the downgrade. One
  that started while the downgrade held the key waited on it, then raised
  `HumanReviewReadOnly` "benchmark Edit access is required to record your review" and
  left no rows.

Read from the code and not replayed:

- A save or a preparation that waits behind a benchmark deletion's final archive meets
  the same benchmark state recheck in `_lock_scope`.
- A preparation that waits behind a grant change, and a writer that waits behind a
  share's removal rather than a downgrade, meet the same Edit recheck.
- A preparation compares its whole inventory across the scope, so it refuses with that
  "prepare again" 409 even when its own group, task and round remain.
- A save with no round left refuses with 409 "no prepared comparison". With only an
  older round left, a save that targets the removed round's presentation can refuse
  with 409, for example "display presentation changed; reload before saving".
- A save replay, with the same presentation, idempotency key and request digest, on a
  round that is left returns through the final read below.
- Open, save and that repeat all end in `read_human_review`, which runs `_authorize`
  again without the write check. If the deletion removed the writer's group, or the
  task from that group, it refuses with 404 "no human review group", even when a ready
  round of the family is left.
- That read, and the open and save paths before it, run `_samples_allowed`, which
  refuses with 404 "review evidence is unavailable" when any sample's run is purged or
  hidden from the caller.
- An open that creates a presentation, and a save that records a new decision (not a
  replay), bump review events (`_touch_review_events`) after the wait; that bump's
  foreign-key check can wait as [Events](#events) says.

Without the deletion the same preparation commits, and a request that starts after the
deletion committed gets 404 for a group it removed. This holds for groups on every
lane. No new kind of refusal was added: the benchmark state recheck raises the existing
read-only or Edit 403 again, after the keys.

## Opening a review

A review opens from **Review task outputs** in a run's ⋯ menu (`RunDeleteMenu`), which
the benchmark's Runs list mounts. Any finished run with a task
offers it, whoever launched it; a pending or running run does not.
`GET /runs/{job_id}/human-review` finds the run's group through
`group_job_membership`: its `run_group_jobs` row, or for a slot replacement (which has
none) its `run_group_attempt_executions` row. It returns the task read, and
its `group_id` names the routes the reader uses next. There is no group-level list.

The menu opens the reader only for Edit on a `ready` round: it reuses the caller's
presentation or creates one through open. Every other read result shows as a line beside
the menu, never a dialog, on both pages:

- `unsupported`: "No review covers this run: its launch captured no review settings or
  ran repeat attempts." The read reports this only when the task has no round in the
  run's scope and the run's launch captured no review contract or ran repeat attempts;
  preparing or opening there refuses. The message names this run, not the task, since
  another launch in the scope may still be preparing the task's first round. Rounds are
  per task, so a run whose own launch captured none still opens a round other launches
  prepared.
- Any other state (collecting runs, waiting for artifacts, preparing, insufficient
  outputs): its label and eligible count.
- View on a `ready` round, even with a presentation saved under Edit: read-only, pointing
  at the trial Outputs view.
- A run in no group: the 404 `this run belongs to no run group`.

A shown line follows its group's review events (`useHumanReviewEvents`) and refetches the
run read on each, so it moves with the round; once an Edit reader's round is ready it says
to choose the entry again rather than opening a dialog unasked.

## Reading results

`services/api/src/ge_api/services/human_review_results.py` reads saved decisions back onto the outputs they
judged. A decision counts when it is a presentation's current revision, and only for
outputs of the versions its reviewer showed (`shown_task_ids`; an empty list, saved before
versions were recorded, is every version). A skip judges nothing, so it is in neither
count. A favorite chooses its candidate, and a tie chooses every candidate it names. The role comes from the launch's `RunGroupTask` through
`group_job_membership`, so a run in no group has none. A regrade or another judge's
grading joins no group, so it reads the run it grades through `trial_grades`: that run's
role, counts and decisions, on its own trial page and in every list. Its Review task
outputs, on the trial page or a runs-list menu, opens that run's review
(`/runs/{job_id}/human-review` resolves it the same way; the group still authorizes).
A regrade reads its run only for a reader who can open that run (`trial_visible_to`, or
public tasks when signed out): a grader who lost the run's grant keeps their grading, which
then shows the grader's result alone, like a run no group launched.
`regrade_sources` reads each regrade's source run with no visibility rule, and
`launch_preferences` answers for any run the caller names; `graded_runs` and `run_preferences`
apply the rule above on top, and a stored run row applies it per reader key
(`run-submission.md` "Stored run rows").

- `TrialRead.human_preference` (the trial list and `GET /trials/{id}`) and
  `RunRead.human_preference` (every runs list) carry the role, `review_enabled`,
  `preferred_count`, `decided_count` and `leading`. `leading` marks the winner so far: the
  output holding the most chosen votes across every round of its task's review (one task
  name in one benchmark or owner scope, all its versions), counted as `preferred_count`
  is, so a tie decision is a vote for each tied output. Tied leaders all lead, and no
  output leads before a decision chooses one. `review_enabled` is whether people will review
  the run's output: the launch kept a review snapshot (a task that sets
  `human_review_enabled = false` keeps its role, but no round is ever prepared for it) and
  a round can still take it. None can once the run failed, was cancelled or was purged
  (`NEVER_REVIEWED` in `human_review_contract.py`, which preparation also reads), once a
  rerun superseded it (it holds no slot any more), nor once
  preparation recorded every slot the run holds unavailable for a reason of the run's own:
  any reason but the waiting-artifact codes, the rule the review's unavailable count reads,
  and only from coverage written after the run took its slot (production, 2026-11-03: two
  runs recorded `invalid_completion`). A run with any saved decision, a skip included,
  keeps `review_enabled` and its counts once it closes. A local Docker job holding several slots closes only
  when all of them are unavailable; production jobs hold one. Each page costs five
  queries, not one per row (the coverage read took about 1 ms for every review job; about
  2 ms for the regrade lookup on a 50-run page; 0.25 ms to find the outputs each review
  competes, production 2026-11-03); the QA trials tool
  and plugin inputs, which load trial details in a loop, read their page's in one batch too.
  A run counts each
  decision once, however many of its outputs the round showed.
- `GET /trials/{id}/human-review` lists every reviewer's current decision on each round
  that showed the trial's output: reviewer, round, the blind label, outcome, whether it
  chose this output, and when it was saved. Anyone who can open the trial reads them
  (principal, 2026-11-02), so a reviewer who has not voted may see others' choices.
  Each decision also names the runs it chose (`chosen_runs`: trial, harness, version,
  model), and the read names the review's winner so far (`leaders`, with their counts),
  both among runs the reader can open (`trial_visible_to`); naming the model each
  reviewer preferred was approved on 2026-11-03. When `review_enabled` is true, the
  response also projects `readable_job_id` for the graded run's job via
  `job_readable_to(..., board=True)` (STA-997); `TrialHumanPreference` calls
  `GET /jobs/{job_id}` and shows Review task outputs only when `readable_job_id` is
  non-null, while keeping saved decisions visible for every trial reader.

For an `execution_integrity` launch the web relabels what a user expects to be a score:

- The verifier panel heads the trial "Execution integrity" and shows passed or failed
  (a value between 0 and 1 keeps its number) instead of an overall score. A regrade's
  job joins no run group, so the panel keeps the regraded trial's role on its grading.
- The trial page adds a Human preference section listing those decisions, with Review
  task outputs opening the task's newest round as the run menu does. It takes the role
  from the page's trial detail read, so a missing or unreadable verdict hides none of it.
- The reward cell on the benchmark's Runs list and the task page's Runs
  and Graded runs tables reads "Preferred n of m", with "· Leading" on the winner so far,
  or "Awaiting review" before any decision, linked to that section. Once a decision is
  saved, the cell instead opens the run's votes in a row under it, read from the trial's
  decisions on open: each reviewer (by saved name through `usePersonNames`, "Unnamed"
  when none, never the account id the read carries; this also holds for the trial page's
  section, since #1494), their round, decision and the run it chose, then the
  winner so far. The cell reads this way even when the grader wrote no reward (review
  preparation does not need one). A run holding more than one trial counts across all of them, so its
  cell neither opens votes nor links to one trial; a reviewed launch has one attempt per model, so
  a run with votes holds one trial. When no leader is a run the reader can open, the winner line
  reads "No winner you can open". The row reads the trial's votes again on every open. A Graded
  runs configuration row that sums several runs adds up their votes and leads when one of them
  does, once every run of the configuration is loaded (a partly loaded one shows no sum); each
  run's votes open on its own row. A trial row whose run holds more than one trial keeps its number. The
  task page names no grader dimension beside a preference. The benchmark Runs list's Reward sort
  still orders by the grader's reward, and its header says so.
- A launch that opted out of review, and a run no round can take that has no decision (it
  failed, was cancelled, was purged, or preparation ruled its output out; purged runs are
  listed only on request, and their trials open to admins only), read the grader's
  integrity result in those cells, unlinked: "Integrity passed", "Integrity failed", or
  "Integrity" and a mean between 0 and 1. No decision will come for them, so the trial page
  adds no Human preference section and skips the decisions read, reading `review_enabled`
  from its trial detail. Its verifier panel says no review round shows the output instead
  of pointing at Human preference. The trial page's Gradings of
  this run table keeps each grading's number, since it compares judges of one run.

A `task_score` launch, and a run no group launched, keep their reward everywhere.
Saving a decision invalidates the run lists, task trial and trial decision reads, so
these counts refresh without polling; cached trial summaries count no decision and stay.
Each invalidation names its key prefix (`invalidatePreferenceReads` in
`web/src/data/runs-hooks.ts`), because a keyless one purges benchmark query results.

## Reading documents

Each final document is its own CAS object, named by digest columns on the sample row,
which the content-store sweep reads as references through their `digest_check`s. A
route authorizes, closes its session and streams the object, so no read touches the
vault, decodes a whole JSON payload or holds a transaction across storage I/O. See
[Retained human review documents](human-review-artifacts.md) for headers and sandboxing.

The reader's three views are Original, Full revised output and Redline. Redline is the
revised page with its text changes marked, computed in the browser
(`web/src/lib/document-redline.ts`) from the two frozen documents, so every prepared round
gets it without re-preparing. `DOMParser` reads both documents without running anything.
Their visible text is grouped by block element (paragraph, heading, list item, cell,
button) and diffed by words (Myers, `web/src/lib/text-diff.ts`), block by block and then
inside each changed pair, so inline markup added around or inside unchanged words marks
nothing (a word runs on through inline markup, even an empty or hidden span; only
whitespace or an element that draws a boundary, such as a `<br>` or an image outside any `hidden` element, ends it).
Added words are wrapped in `<ins>` and removed ones placed as `<del>` where they stood; a
removed block sits on its own line before the next unchanged block, or at the page's end
when no kept text follows it; a removed list item before a kept one gets a struck item of
its own. A paired block keeping under half its words shows the old block struck through,
then the new one highlighted; a shared-word count bounds that first, so a rewritten block
is never diffed word by word. If marking throws, Redline shows the frozen text redline and
says the page could not be marked. The result keeps the document's CSP meta (its
`style-src 'unsafe-inline'` allows the marks' style attributes) and shows in the same
`sandbox=""` iframe. New v2 documents omit the unsupported `navigate-to` directive;
older frozen documents retain their original CSP. Each mark carries its colours,
`display`, `visibility` and `opacity` as `!important` declarations on its own `style`
attribute, which no page rule can
override; a mark inside a part the page hides with `visibility` stays hidden with it. One
added `<style>` spaces a struck word from its replacement. Marks cover text only: a
changed image, chart or diagram label (SVG text), link target, style or spacing
(indentation and line breaks, `pre` included) is not marked, which the view says, and text
in `style`, `title`, `svg` or under a `hidden` element is ignored. When either document
has no page text, Redline shows the frozen text redline instead and says so.

## Readiness

Before a task has a round, the task read (which the run read returns) takes its state
from the inventory: fewer than two finished successful runs while others still run
report `collecting_runs`, and two finished successes (or every slot final) report
`awaiting_preparation`. `intended_count` sums the in-scope groups' targets. On every
lane, the read and the export count a slot only when the reader can open the run it holds
now, purged or not, so a run closed to them is left out and the launch's other runs still
count. A round's own samples always count, since nobody reads a round without access to
each of them; one whose slot now holds a run closed to the reader counts as eligible, and
that run's state is left out. A launch the
inventory refuses (no captured contract, or repeat attempts) reads `unsupported`, while
preparing and opening it still answer 409. A ready round counts its samples and a
non-ready one counts eligible coverage entries.

Only the worker prepares, so the API process never reads a run's retained outputs for a
review. Job finish triggers preparation after its execution transaction, and the
`human_reviews` step of the deployment's one reconcile (every 300 s) repairs pending work
in bounded batches ordered by each pair's last attempt. It first sends one probe
statement, so one snapshot, asking whether any raw request is queued, seeding is
unfinished or a recipient waits on this deployment; when none does, the pass rolls
back and the selector below does not run, so an idle pass reads no run or round
history. Due work with no capture row, such as a write made under
`session_replication_role = replica`, is not found by an idle pass. If the probe fails, the
pass takes the plain due pick, as a failed shadow read does.
The predicate `review_snapshot IS NOT NULL` matches the partial index `ix_run_group_tasks_reviewed`
on `task_id`. The full selector takes tasks with a job that finished after their
`review_prepared_at`, a slot whose automatic retry decision was settled
after it (`automatic_retry_evaluated_at`, with no new finish), or any matching round with
`artifacts_pending`. The start-time retry drain prepares each source it settles once its
decisions commit, as a finish does, so the sweep's check only covers a crash in
between. The sweep also takes a group whose task was never prepared when its scope
already has a round: the launch has no finish yet but adds to that round's intended
count and running coverage. Preparing stamps the scope, so it is taken once. The stamp
skips a never-prepared group the pass did not see: a launch that joined mid-pass was not
counted, so it stays due for the next sweep.
A running job is never polled, and a worker takes only its own deployment's runs. One scope's task is
prepared once per pass, as the first selected submitter who still has Edit access, with
that submitter's own role; when every selected submitter is refused, the scope's other
submitters are tried, then the benchmark's owner for a shared scope, before the task
settles. An operator's
launch of someone else's benchmark therefore prepares. Selection locks task rows with
`SKIP LOCKED`, re-reads those locked rows in a fresh statement to drop any whose scope,
family, submitter or deployment membership changed after the pick snapshot (keeping
pick order and leaving changed rows pending). The worker commits `review_last_attempted_at`
and a fresh `review_claim_token` on the kept rows before preparation, so a revoked grant
or a failing task cannot monopolize the window.
The worker calls `prepare_human_review_with_receipt`, which returns an internal
`HumanReviewPreparationReceipt` carrying the verified `scope_key`, `family`,
`covered_owners`, `inventory_digest`, per-owner `owner_deployments` and source routes
on every successful exit (empty, unchanged, no-op update and written round). Public
`prepare_human_review` keeps returning `HumanReviewRead`. Under `_lock_scope`,
`_record_preparation` verifies that scope, family, covered owners and per-owner deployments match
alongside `inventory_digest` before writing, rejecting an equal digest in a moved scope
with `HumanReviewConflict`. Every initial and widened attempt checks its receipt against
the claimed scope, family, attempted `(group_id, task_id)` owner (rejecting empty reads)
and that owner's deployments; a mismatched, empty or missing receipt invalidates the whole mark
including earlier refusals, skips marking and leaves the scope retryable. `review_prepared_at`
moves only for `covered_owners` belonging to that deployment and still in the fresh scope after
a matching preparation commits, or on all-refused only for attempted refused `(group_id, task_id)`
owners still in that fresh scope (never replacing the scope filter with a list). A crash or error
leaves the task for the next sweep. A failed preparation can clear a stamp only
while its claim still matches. Failures never change a run's outcome.

The reconcile includes delivered work and unresolved changes alongside the full
selector. A finish that commits late still counts even if its timestamp precedes
the stamp. The worker transfers requests in short transactions through the highest
ID visible at the start of the pass. Each pass starts over, so a lower ID that
commits late still counts. For outstanding work, the worker streams requests and
routes and stages eligible owners in temporary tables before locking the oldest
available owners. Direct job events still select by job.

Before inventory, the worker records exact recipient IDs, owner state and job
routes. Preparation verifies the current slots and retained predecessors, even
when a round appears unchanged. Both the recorder and the later mark check source
generations and pin membership under row locks before commit. The mark consumes
only observed IDs for qualifying owners on this deployment. A lower ID committed
later remains due. A pending round keeps its file retry until transfer observes
that it cleared, moved or disappeared. See
[ADR-0055](../adrs/adr-0055-pending-human-review-selection.md) for lock order and rollout.

## Events

`run_group_review_events` is one counter per group, published to Zero as only the group
ID and revision. Recording a change to a round, creating a presentation and saving a
decision bump it, in one statement, for every in-scope group that has the task, including
one whose own launch captured no review, since its runs open the same round; the
first bump creates each row. The bump's foreign-key check may wait on a deletion that
locks the group. A deletion of the writer's own task holds that family's review key
before any row, and both transactions of a deletion of the writer's benchmark hold that
benchmark's review key before any row, so neither waits on the writer while holding the
group. Zero display events (`run_group_review_events`) install no triggers on core tables.
Separately, migration `859b4c2e1f0a` (`STA-859B`, rendered from
`services/api/src/ge_api/services/human_review_capture.py`) installs private, FK-free
append-only capture triggers into `human_review_requests` across the nine review source
tables (`job_submissions`, `run_group_attempt_executions`, `run_group_jobs`,
`run_group_attempt_current_executions`, `run_group_tasks`, `run_groups`,
`run_group_task_revisions`, `human_review_collections`, and `tasks`), plus
`job_submissions.review_route_token` (rotated `BEFORE UPDATE` on deployment changes),
`run_group_tasks.review_claim_token`, and private `human_review_recipients` and
`human_review_capture_state` tables. These capture triggers take no foreign keys, no
advisory locks, and no deferred settlement pass in ADR-0054's commit order, and
none of the capture tables or token columns is published to Zero; `prepare_reviews()` keeps
the full selector for every pass that is not idle and ends an idle pass in the probe
above (Slice E, `ADR-0055`). The `runGroups.reviewEvents` query opens a row by the group's stored keys
(`run_group_keys`, [zero display sync](zero-display-sync.md)), and the web
invalidates that group's review reads (an open reader, a run menu's shown line) when the
revision changes, with no per-item timer. A group with no row simply has no events.

## Not established here

Focused unit and API checks do not establish browser, migration, lane or release
acceptance. Those results are recorded with the change that claims them.
