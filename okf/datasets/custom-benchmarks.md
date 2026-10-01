---
type: dataset
title: "Custom Benchmarks and One-Step Forks"
description: "Private, user-owned benchmarks built from forked tasks: the fork path, image inheritance, private saves, membership, and runs over them."
resource: "services/api/src/ge_api/services/custom_benchmarks.py"
tags:
  - dataset
  - custom-benchmark
  - fork
  - privacy
timestamp: "2026-09-30T20:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
verified:
  by: "claude/custom-benchmarks"
  at: "2026-10-01T21:00:00Z"
  details: "PR 577 CodeRabbit review (2026-10-01): an unticked state-dump box counts as staged only with a stateful app selected (drops the state-dump choice once no stateful app is selected). Earlier: PR 577 twenty-sixth review round (2026-10-01): settlement is tracked to each group's real end, not inferred from leaving the page (rereads the members for a group first seen finished, once; follows a running group pushed off the first page until it really settles). Earlier: PR 577 twenty-fifth review round (2026-10-01): the 30 s member poll is replaced by a reread when a run group settles (rereads the members when a run group settles, and not on a timer); member changes wait out a pending launch (holds a membership change until a pending launch settles). Earlier: PR 577 twenty-fourth review round (2026-10-01): Archive waits on an unsaved order (holds Archive while the order has unsaved edits); members poll on Tasks (polls the members while Tasks is open, and not on Runs); Save version waits on unapplied app choices (app-selector suite); a launcher unmounted mid-launch releases its page's lock (releases its page's launch lock when it unmounts mid-launch). Earlier: PR 577 twenty-second review round (2026-10-01): an order save stays pending across a members refetch (keeps an order save pending across a members refetch); archive and field saves skip the member refetch (archives without reading the members again). Earlier: PR 577 twenty-first review round (2026-10-01): Save version waits on staged Harbor edits (holds Save version while Harbor edits are staged). Earlier: PR 577 twentieth review round (2026-10-01): an order save or launch pending in the table holds Edit and Archive (holds Edit and Archive while an order save is in flight; holds Archive while a launch is in flight); an archived empty benchmark offers no fork hint (offers no fork hint on an archived empty benchmark); the locking sentence now matches the code. Earlier: PR 577 nineteenth review round (2026-10-01): Save version re-checks draft writes at click time (never saves a version past instruction text typed just before the click); member rows render a page at a time (renders the members a page at a time, with the whole order kept); the catalog page keeps its launcher mounted under Runs (keeps the launcher mounted across a visit to Runs). Earlier: PR 577 eighteenth review round (2026-10-01): an archive or field save holds the table and launcher too (holds the table and the launcher while an archive is in flight); the same-page link sentence now says it switches in place and only BenchmarkRuns remounts. Earlier: PR 577 seventeenth review round (2026-10-01): both benchmark pages key by id alone and take their tab from useUrlView, so a tab's own URL update no longer remounts them (keeps an unsaved order when the tab's URL update comes back as props; keeps the selection when the tab's URL update comes back as props). Earlier: PR 577 sixteenth review round (2026-10-01): an emptied order survives a refetch (keeps an order emptied on purpose when the members are read again); Tasks stays mounted under Runs (keeps an unsaved order across a visit to Runs); no version of the owner's private task offers Submit (offers no Submit on the owner's superseded private version either); saveVersion has a docstring. Earlier: PR 577 fifteenth review round (2026-10-01): the selection holds while a launch is in flight, on both pages (holds the selection and the order while a launch is in flight; holds the selection while a launch is in flight; tells a controlling page while a launch is in flight). Earlier: PR 577 fourteenth review round (2026-10-01): Edit holds during an archive (holds Edit while an archive is in flight); a stale-order refusal reads the members again (reads the members again when a saved order is refused as stale); the two create flows are serialized (holds each create flow while the other is in flight). Earlier: PR 577 thirteenth review round (2026-09-30): a dirty order whose members are all gone is dropped so the next fork reseeds (drops a dirty order once every member it held is gone). Earlier: PR 577 twelfth review round (2026-09-30): a failed first benchmark or members read offers Retry (retries a failed first benchmark read; retries a failed first members read); the mocked run components have docstrings. Earlier: PR 577 eleventh review round (2026-09-30): Save version waits for draft writes (holds Save version while a draft write is in flight); Edit replaces Submit on the current private version (offers Edit in place of Submit on the owner's current private version); Edit invalidates the resumed draft (marks the resumed draft's cached workspace stale before opening it); the header toggle holds while creating (holds the header toggle while a benchmark create is in flight); an archive after unmount does not navigate (drops the archive redirect once the page unmounts); useMountedRef is shared. Earlier: PR 577 tenth review round (2026-09-30): the post-save redirect is dropped once the workbench unmounts (drops the post-save redirect once the workbench unmounts); new test Wrapper components have docstrings. Earlier: PR 577 ninth review round (2026-09-30): a failed base refetch keeps Save version (keeps Save version when a known base fails to refetch, with a Retry); a pending benchmark create is aborted on unmount (drops a pending benchmark create's navigation once the page unmounts); the saved-version fixture returns state draft as the API mints it. Earlier: PR 577 eighth review round (2026-09-30): editors lock during a save (locks every draft editor while a version is saving); an unsaved order survives a membership change and saves against its base (keeps an unsaved order through a membership change, and saves against what it read); a pending Edit is aborted on unmount (drops a pending Edit's navigation once the page unmounts); forkTask and renderTask have docstrings. Earlier: PR 577 seventh review round (2026-09-30): a failed benchmark refetch keeps the page (keeps the page mounted when a benchmark refetch fails, with a Retry). Earlier: PR 577 sixth review round (2026-09-30): a save invalidates the superseded preview (marks the superseded version's cached preview stale after a save); a failed member refetch keeps the table (keeps the table and launcher when a member refetch fails, with a Retry); the task parser requires visibility (refuses a task read that carries no visibility); test helpers have docstrings. Earlier: PR 577 fourth review round (2026-09-30): a saved order keeps the launcher and selection (keeps the launcher and selection through a saved order). Earlier: PR 577 third review round (2026-09-30): Keep and the order controls are held while a request is in flight (holds Keep while an archive is in flight; locks move and remove while the order is saving). Earlier: PR 577 second review round (2026-09-30): the dialog links to the benchmark page again (creates a prefilled benchmark on the first chunk); a create refetches My benchmarks (refetches the benchmark list after a create); failed private-benchmark lists show Retry on My tasks and the index (says the benchmark list failed, and retries it; says my private benchmarks failed to load); Edit invalidates the draft list (marks the cached draft list stale once Edit opens a draft). Earlier: PR 577 review round (2026-09-30): custom-benchmark-detail.tsx keys by view and group, reads members only on Tasks, keeps the launcher mounted and caps a subset at MAX_SUBSET_TASKS; the task page's Edit needs can_edit and the draft action waits for its base (custom-benchmark-detail, workbench and authoring-client suites). Earlier: Custom benchmarks, layer 3 benchmark pages (2026-09-30): read against custom-benchmark-detail.tsx (local order, Save order with expected_task_ids, archived and empty states), custom-benchmark-cards.tsx, benchmarks-index.tsx, tasks/page.tsx and both workbenches; custom-benchmark-detail, benchmarks-index, tasks page and workbench suites. Earlier: PR 576 twelfth review round (2026-10-01): only \\, and \\\\ are tag escapes (keeps a typed backslash that escapes nothing); the My tasks header names the forks beside its count (lists the caller's forks apart from their own tasks). Earlier: PR 576 eleventh round, form (2026-10-01): lengths count code points (counts tag, name and description lengths as the API does, by code point); a comma in a tag is escaped so it survives an edit (keeps a stored comma-bearing tag whole through an edit). PR 576 eleventh review round (2026-10-01): the lineage evidence names the test as it now reads (asks for the caller's forks by lineage, whatever their visibility; it sends forked=true and no visibility filter). Earlier: PR 576 tenth review round (2026-10-01): a chosen benchmark must be in the refreshed live list (holds the fork once the chosen benchmark leaves the refreshed list). Earlier: PR 576 ninth review round (2026-09-30): the dialog traps Tab and restores focus (keeps Tab inside the dialog and returns focus to its opener) and titles itself with the resolved count (titles the dialog with the resolved task count). Earlier: PR 576 eighth review round (2026-09-30): a stalled fork can be closed and its request aborted (lets a stalled fork be closed, and stops its request); a task a publication holds twice forks once (forks a task a publication holds twice only once). Earlier: PR 576 seventh review round (2026-09-30): a failed registry refetch keeps the cached taxonomy controls (keeps cached taxonomy controls when a registry refetch fails, with a Retry). Earlier: PR 576 sixth review round (2026-09-30): the description input stops at 4,000 characters (stops the description at the API's 4,000 characters). Earlier: PR 576 fifth review round (2026-09-30): a whole-benchmark fork walks the publication in corpus order (reads a publication's tasks in its corpus order; forks a whole benchmark by paging every task id in) and closing the dialog aborts it (aborts the task resolution when the dialog closes); the form holds a tag past 128 characters. Earlier: PR 576 fourth review round (2026-09-30): tags past 20 hold the form (keeps every typed tag and holds the form past the 20-tag limit); the registry goes stale (lets the taxonomy registry go stale so a later deploy's registry is read). Earlier: PR 576 third review round (2026-09-30): My tasks lists forks by lineage (lists the caller's forks apart from their own tasks; asks for the caller's forks by lineage, whatever their visibility) and shows a failed forks list with Retry (says the forks list failed, and retries it). Earlier: PR 576 second review round (2026-09-30): a failed benchmark list shows an error with Retry, not none yet (says the benchmark list failed instead of none yet, and retries it); no link to the benchmark page this layer lacks (creates a prefilled benchmark on the first chunk); a stored comma tag renders without looping (shows a stored tag that holds a comma); Cancel is held while busy (holds Cancel while a create is in flight). Earlier: PR 576 review round (2026-09-30): only a 4xx fork answer offers retry; a refusal before any fork returns to the form; the form requires primaries only on the axes the API stores; tags keep their comma while typed; the list client reads every page (custom-benchmarks-client, fork-dialog and custom-benchmark-form suites). Earlier: Custom benchmarks, layer 2 fork UI (2026-09-30): read against custom-benchmarks-client.ts (forkInChunks, refused, prefillTaxonomy), fork-dialog.tsx, custom-benchmark-form.tsx and benchmark-detail.tsx; custom-benchmarks-client, fork-dialog and benchmark-detail suites. Earlier: PR 575 eleventh review round (2026-10-01): a fork batch takes identity locks in name order (test_a_fork_batch_takes_identity_locks_in_name_order); the downgrade refuses while custom benchmarks exist (test_custom_benchmark_downgrade_refuses_while_benchmarks_exist). Earlier: PR 575 tenth review round (2026-10-01): a fork approval locks its parent before the identity, as resuming the fork draft does (test_a_fork_approval_takes_its_parent_before_the_identity); nested test helpers have docstrings. Earlier: PR 575 ninth review round (2026-09-30): the reorder binds its ids as one array (test_a_reorder_binds_its_ids_as_one_array); fork names have no ceiling (test_fork_names_run_past_a_thousand); every new test function has a docstring. Earlier: PR 575 eighth review round (2026-09-30): one lock order stated and followed: the save takes its task FOR NO KEY UPDATE (test_a_private_save_does_not_wait_on_a_launch_s_task_key_check), approval takes identity before its base task (test_approval_takes_the_identity_lock_before_the_base_task), the repoint locks benchmarks by id (test_a_repoint_locks_shared_benchmarks_in_id_order). Earlier: PR 575 seventh review round (2026-09-30): a saved revision is refused for review (test_a_saved_revision_cannot_then_be_submitted_for_review); taxonomy key lists are bounded (test_taxonomy_keys_are_bounded_before_the_registry_reads_them). Earlier: PR 575 sixth review round (2026-09-30): a reorder renumbers in place with no task lock (test_a_reorder_takes_no_lock_on_its_member_tasks); order lists are bounded (test_a_reorder_names_at_most_100_000_tasks); the migration entry points have docstrings. Earlier: PR 575 fifth review round (2026-09-30): parents fork in id order (test_two_batches_of_the_same_parents_in_either_order_never_deadlock); tags are capped at 128 characters (test_each_tag_is_at_most_128_characters). Earlier: PR 575 fourth review round (2026-09-30): the mint resolves taxonomy (test_a_saved_version_resolves_its_declared_domain); a revision under review is sealed (test_a_revision_under_review_is_sealed_from_a_private_save); the save takes the identity lock first (test_a_private_save_takes_the_identity_lock_before_the_task_lock). Earlier: PR 575 second review round (2026-09-30): fork parents are share-locked before visibility is read (test_a_fork_waits_for_a_share_revocation_and_then_sees_it); fork names are slugged (test_a_parent_name_outside_the_fork_charset_forks_under_a_slug) and found in one query (test_the_next_free_fork_name_costs_one_query); a private save locks task then draft (test_a_private_save_takes_the_task_lock_before_the_draft_lock). Earlier: PR 575 review round (2026-09-30): a fork is accepted only from an accepted parent, else draft (test_a_fork_of_a_parent_mid_review_starts_as_draft); the draft follows its saved version (test_the_same_draft_saves_again_as_the_next_version); a save repoints live benchmarks only and stamps updated_at (test_a_save_leaves_archived_benchmarks_and_stamps_live_ones); the list is a Page (test_my_benchmarks_list_is_a_page); custom benchmark and fork responses are private, no-store; ck_run_groups_one_task_source is added NOT VALID then validated (test_one_task_source_is_added_without_a_blocking_scan); member selection share-locks the benchmark (test_membership_cannot_change_under_a_comparison_being_prepared). Earlier: Custom benchmarks layer 1 review fixes (2026-09-30): an unedited draft is refused as 'nothing changed' instead of a mismatch (test_an_unedited_draft_is_refused_as_unchanged); a private save mints a draft (AWS Batch and source builds stay closed to unreviewed bytes); an unforkable parent refuses the request by id inside a savepoint; test_a_saved_version_keeps_only_the_images_it_still_references and test_an_unforkable_parent_is_refused_by_name_and_nothing_is_written. Earlier: New note (2026-09-30), stack layer 1 (API). Read against custom_benchmarks.py (registry-owned taxonomy caps, owner-only reads, archive refusal, reorder never adds and refuses a changed member set), forks.py (fork_for_user, inherit_image_bindings, _free_fork_name, parent state inherited), private_versions.py (owned private base only, no gate or review, members repointed), run_groups.py (custom_benchmark_digest, unset source key popped from the request digest) and the migration."
  method: "Read against the code; test_forks_api.py, test_forks.py, test_custom_benchmarks_api.py, test_custom_benchmarks_constraints.py, test_private_versions.py, test_run_groups_custom_source.py and test_migrations.py. Earlier: Read against the code; test_forks_api.py, test_forks.py, test_custom_benchmarks_api.py, test_custom_benchmarks_constraints.py, test_private_versions.py, test_custom_benchmark_locks.py, test_run_groups_custom_source.py and test_migrations.py."
  status: pass
stale_after: "2027-09-30"
related:
  - "okf/architectures/run-submission.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/ui-lab-consoles.md"
covers:
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/routers/forks.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
  - "web/src/components/fork-dialog.tsx"
  - "web/src/components/custom-benchmark-form.tsx"
  - "web/src/data/custom-benchmarks-client.ts"
  - "web/src/data/custom-benchmarks-hooks.ts"
  - "web/src/components/custom-benchmark-cards.tsx"
  - "web/src/app/(app)/benchmarks/custom/[[]id]/page.tsx"
  - "web/src/app/(app)/benchmarks/custom/[[]id]/custom-benchmark-detail.tsx"
---

# Custom Benchmarks and One-Step Forks

A custom benchmark is a user's own ordered list of owned tasks, with a name,
a description, taxonomy and up to 20 tags of at most 128 characters each. Each taxonomy
key list holds at most 32 keys of at most 128 characters, bounds above every
registry cap, so oversized input is refused before the registry reads it. It is private: only its owner (and an admin)
reads it, and it never enters `/datasets`, the catalog filters or their facets.
The benchmark has no converter, licence or upstream source; individual member
tasks retain their own provenance and licensing.

## Forking

`POST /forks` takes up to 50 visible task ids and, optionally, a target: an
existing live benchmark the caller owns (`benchmark_id`) or the fields to create
one (`new_benchmark`). One request is one transaction. For each parent,
`fork_for_user` runs the one-step `fork_task` under the caller's own org
(`org = user_id`), naming it `<parent>-fork`, then `-fork-2` and so on while a
task or an open new-task draft holds the name, with no ceiling; one query reads
every name under the stem. The stem is the parent's name with each run of characters outside
`[A-Za-z0-9._-]` turned into one dash, since ingest accepts any name after the
slash. Parents are share-locked in id order before visibility is read, so a share
revocation (which locks the task `FOR UPDATE`) lands wholly before the check or
waits for the fork. Parents are forked in the order of their new names (stem,
then id), so any two batches take the identity locks those names need in one
order, whichever parents they name;
the response and the benchmark keep the request's order. The fork is `private`, keeps the
parent's `provenance` (a fork of a benchmark task is still benchmark-derived),
records `forked_from_digest`, and is `accepted` when its parent is, so the AWS
Batch and approved-source checks in `sandbox.py` treat it like its parent. Any
other parent state starts the fork as `draft`: a mid-review state has no
submission or gate row behind it on the fork.
`inherit_image_bindings` copies the parent's `TaskEnvironmentImage` rows, so the
fork resolves the same registry images without a rebuild. A missing or invisible
parent refuses the whole request with 404 and nothing is written; an archived or
foreign benchmark is refused before any fork. A parent whose stored bundle cannot
be forked (a legacy tarball or a corrupt object) refuses the request with 409
naming that task, and the savepoint undoes the request's other forks.

The web sends 25 ids per request, in order. Only the first request may carry
`new_benchmark`; every later one targets the id the first returned, so a retry
never creates a second benchmark. A failed request stops the run, shows how many
were forked and which task failed, and "Retry remaining" resumes from that chunk.
Retry is offered only for a 4xx refusal. With no answer or a 5xx the chunk may
have committed, so the dialog sends the user to My tasks instead of re-sending
it. A refusal before anything was forked (a taken name, invalid fields) returns
to the form with the choice and fields kept and the server's reason shown. The
form requires a primary only on the axes the API stores (domain, capability,
environment), matching the server, so a new registry axis cannot block it.
When the owner's benchmark list fails to load, the dialog says so with a Retry
instead of reading as "none yet". The finished dialog links to the benchmark it
filled, else to the one fork, or to My tasks for several. Tags are compared with
the tags last shown, and a comma inside a tag is shown as `\,` (a backslash as
`\\`; any other backslash is kept as typed), so a stored comma-bearing tag survives
an edit; Cancel waits for a create.
Tags past the API's 20 are kept and shown with a message that holds the save,
rather than dropped, and so is a tag past 128 characters. The name stops at the
API's 200 characters and the description at its 4,000. Every length is counted in
code points, as the API's `max_length` counts them, not UTF-16 units. The taxonomy registry goes stale after ten minutes, so a
form reopened after a deploy reads the new one. A failed registry refetch keeps
the cached taxonomy controls, with the error and a Retry above them.

## Membership

`custom_benchmark_tasks` pins each member to an exact `(task_id, task_digest)`
pair by foreign key, in `ordinal` order. The service admits a task only when its
contributor is the benchmark's owner and `forked_from_digest` is set, so forking
is the only way in. `PUT /custom-benchmarks/{id}/tasks` takes the full list in
its new order with `expected_task_ids`, the members the client read; a member
left out is removed, an id that is not a member is refused, so reordering never
adds, and a member set that changed since the read is refused with 409 so a stale
tab cannot drop a fork added elsewhere. Each list holds at most 100,000 ids. The
reorder deletes dropped members and renumbers the rest with one `UPDATE` over
`unnest(ids) WITH ORDINALITY`, the ids bound as one array (one bind each would
pass Postgres's 32,767 limit), never re-inserting a row, so it takes no lock on a member task; the `(benchmark_id,
ordinal)` key is `DEFERRABLE INITIALLY IMMEDIATE` so one statement can permute
it. Taxonomy keys are validated against
`TAXONOMY_REGISTRY` (domain and capability need a primary, the registry's caps
apply) and stored with its version. `visibility: public` is refused with 422
until publishing exists. Names are unique per owner among live benchmarks;
archiving frees the name and refuses further edits, forks and launches (409).
`GET /custom-benchmarks` is a `Page` (`limit`, `offset`) of the caller's live
benchmarks, most recently changed first. Every response under
`/custom-benchmarks` and `/forks` is `private, no-store`.

## Private saves

Editing a fork opens a successor draft (`POST /tasks/{id}/drafts`).
`POST /drafts/{id}/versions` saves it as the task's next version with no gate,
no submission and no review, because nothing private is published. It is refused
for a new-task draft, a stale revision, an unedited draft ("nothing changed"),
and a base the caller does not own or that is not private. The new version lands
as `draft`: docker and gcpbatch run it with no review, while AWS Batch and
source-image builds, which run accepted tasks only, stay closed to edited bytes
until they are reviewed. One lock order governs every writer here: the
task-identity lock, then the task, then the draft, then benchmark rows in id
order. Ingest, authoring's edits, the save and approval all take it (approval
takes the identity lock before its base task, and a fork draft's parent before
the identity, as resuming that fork draft does), and the save's repoint locks the
owner's benchmarks sorted by id whatever the query plan. The save locks the task
`FOR NO KEY UPDATE`, since it changes only `superseded_by_task_id`, so the
key-share check a launch's job row or a membership row makes never waits on it. A revision under review is sealed from a private save, since its
approval mints it. The reverse holds too: a revision already saved as a version is
refused for review (409), since its approval could not mint it again. The mint resolves the bundle's declared domain and category
through the taxonomy registry, as ingest does, so the version stores labels. It inherits the base's image bindings for the references
it still uses. The draft's base moves to the new version, so the same draft saves
again as the one after. Each of the owner's live benchmarks holding the old
version moves to the new one and gets a fresh `updated_at`; an archived one keeps
the version it held.

## Runs

A run group names exactly one task source: `dataset_id` or `custom_benchmark_id`
(`ck_run_groups_one_task_source`, added `NOT VALID` then validated after a
commit so the scan of existing rows blocks no writes, and a validator on the
request). The migration's downgrade refuses while any custom benchmark, or any
run group over one, exists, so a rollback never drops user data. Over a custom
benchmark, "all" means every member in order and a subset must be members. The
group's manifest digest is `custom_benchmark_digest` over the whole
`[ordinal, task_id, digest]` membership, so the comparison fingerprint moves when
a member's version does. The request digest pops an unset source key, so a
dataset request hashes exactly as it did before this source existed. Only the
owner launches, and not over an archived benchmark. Selecting the members
share-locks the benchmark row until the submission commits; every membership
writer locks it `FOR UPDATE`, so comparison siblings see one membership.

## Where it shows

- **Benchmark tasks**: every row has Fork, and "Fork selected (n)" sits with the
  selection controls; a whole-benchmark selection pages its ids in 500 at a time
  from `GET /datasets/{id}/tasks`, in the publication's corpus order, forking a
  task held at two ordinals once, and closing the dialog aborts that walk. Close
  stays available while forking and aborts the request in flight; forks that
  already landed show in My tasks. A chosen benchmark must still be in the live
  list, so one archived meanwhile is not resent. The dialog's heading counts the resolved tasks;
  Tab stays inside it (`trapTab` in `lib/modal-focus.ts`, shared with the command
  palette), and closing returns focus to the control that opened it.
- **My tasks**: "Create custom benchmark", a "My benchmarks" list, and a "Forks"
  list (`contributor_id` = me, `benchmark_reference`, `forked=true`), by lineage,
  so a fork its author shared stays listed. The header's count is the caller's own
  tasks, with the forks named beside it ("0 tasks · 1 fork"). My tasks no longer
  forks. A create
  refetches the benchmark list, and a list that fails to load says so with a Retry. Leaving
  the page aborts a pending create, so it never navigates. Both create flows (New task and the benchmark) are held while either runs.
- **Benchmarks**: a "Mine" section above the catalog, from its own query; a failed
  load shows an alert with a Retry instead of hiding the section.
- **`/benchmarks/custom/{id}`**: fields and edit, members with move and remove
  kept local until "Save order", the launcher over the selection, the Runs tab,
  and Archive. An empty benchmark says to fork into it, unless the reader cannot edit it
  (archived or read-only), when it says only "No tasks."; an archived one is
  read-only; an archive that finishes after the reader left does not navigate.
  The launcher mounts on first use and is hidden, not unmounted,
  while the order is unsaved or the selection empty, so its settings survive. A
  subset holds at most `MAX_SUBSET_TASKS` (500), the API's cap. The Runs view
  reads no members, and a same-page `?view=runs&group=` link switches to Runs in
  place (`useUrlView`), remounting only `BenchmarkRuns`, which is keyed by group.
  Member rows render 100 at a time (`MEMBER_PAGE_SIZE`) with Previous and Next;
  the order, the selection (Select every task included) and moves span every page.
  While an archive or a field save is in flight the table and the launcher are held
  with the header. While a launch is in flight the selection and the table are held (the launcher's
  `onLaunchingChange`; the catalog benchmark page holds its selection the same way).
  While an order save or a launch is pending in the table, it tells the page
  (`onPendingChange`) and Edit and Archive are held with the move and remove
  controls; an archive in flight also holds Keep, so nothing a request did not
  carry is shown as kept. Only the save's own outcome ends it; a members refetch
  landing meanwhile does not. A field save or an archive refetches the benchmark
  and the list alone (`refreshFields`), never every member page. Archive is held
  while the order has unsaved edits (`onDirtyChange`), since archiving freezes the
  membership; Edit is not. Run counts move when a run group over the benchmark
  settles, so the page watches its run groups (`useMembersRefreshOnSettle` over
  `useRunGroups`, shared with the Runs tab) and rereads the members once per group
  that settles: one seen going inactive, one first seen already inactive, or one
  pushed off the first page by newer groups, which is followed on its own query
  until it settles. Never on a timer, since a reread walks every member page. While a launch is pending,
  member changes wait (no reseed, no empty state) until it settles.
  A saved order re-seeds the table's local order in place, so the launcher and
  the selection survive the save. A membership change under an unsaved order
  keeps the order and says so, unless it holds members and none is left, when it is
  dropped and the table reseeds (an order emptied on purpose is kept). The Tasks
  view stays mounted, hidden, while Runs shows, and the page is keyed by benchmark
  alone (`useUrlView` adopts a `?view=` change in place, as the catalog page does),
  so an unsaved order survives the tab switch and its URL update. Save is checked against the order the edits began
  from, so it is refused (409) rather than dropping a member added since; the
  refusal reads the members again, so the notice shows and Discard adopts them.
  A failed member or benchmark read shows the error with a Retry (`LoadError`):
  in place of the page on a first load, above the cached page on a refetch.
- **Task workbench**: Edit shows on the owner's private task when the workspace's
  `can_edit` is true (the current version), in place of Submit; opening it
  invalidates the cached draft list and the draft's cached workspace, so My tasks
  shows a new draft and a resumed one opens at its current revision, and leaving
  the page aborts a pending Edit so it never navigates. A save invalidates the superseded
  version's cached preview, so its Edit does not linger. Its draft shows "Save version" in
  place of Submit, and neither until the base task has loaded (a failed refetch
  keeps the base already read and offers a Retry); while it saves,
  every draft editor is locked, so no edit lands on a revision it did not save,
  and Save version waits while any draft write (instruction, apps, compile; the
  `draftMutationKeys.write` key) is still in flight, checked again at click time
  because the blur that flushes typed text starts its write in the same gesture,
  and while the Harbor editor holds staged operations or a file edit not yet
  compiled, or the app selector holds a base or app choice not yet applied (a
  state-dump choice counts only while a stateful app is selected) (both `onStagedChange`), since the redirect after a save would discard
  them. Leaving
  the page mid-save drops the redirect; the saved version still lands in My tasks.

## Owned generated tasks

`POST /custom-benchmarks/{benchmark_id}/tasks` appends exact owned private task IDs in request order under sorted task and benchmark locks. It rejects foreign tasks and archived benchmarks and keeps duplicates once. Skill2Env tasks therefore join an owned benchmark without being forked first. Runtime receipt eligibility remains separate from benchmark membership and publication approval. See [Skill2Env](../architectures/skill2env.md).
