---
type: dataset
title: "Custom Benchmarks and One-Step Forks"
description: "Private, user-owned benchmarks of exact owned task versions: the fork path, image inheritance, private saves, membership, and runs over them."
resource: "services/api/src/ge_api/services/custom_benchmarks.py"
tags:
  - dataset
  - custom-benchmark
  - fork
  - privacy
timestamp: "2026-10-11T19:17:03.386139+00:00"
status: stable
sources:
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/custom_benchmark_limits.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
verified:
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T19:17:03Z"
    details: "Benchmark rounds review round 4 (2026-10-11): the rounds paragraph says trials join each group's current jobs once each."
    method: "Read the sentence against benchmark_rounds.current_jobs, _trials and _configs; test_a_job_that_runs_several_slots_is_joined_to_its_trials_once covers it. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T18:54:02Z"
    details: "Benchmark rounds review round 3 (2026-10-11): the rounds paragraph says a column lists every judge of its trials, the read follows a trial to its standalone regrade, and running lasts until the job's own status is final."
    method: "Read the sentences against benchmark_rounds._trials (the regraded branch), _configs and _column, and run_group_reruns.unsettled_groups; test_benchmark_rounds covers the three. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T18:25:13Z"
    details: "Benchmark rounds review round 2 (2026-10-11): the rounds paragraph says cells are read per round's own listed tasks, column summaries are summed in SQL and a round carries running; the rerun paragraph says the key is bound to its source, a subset keeps one member per task, implicitly bound credentials refuse another caller, and an undecided automatic retry refuses a rerun."
    method: "Read both paragraphs against services/benchmark_rounds.py and services/run_group_reruns.py (rerun_request, _rerun_key, unsettled_groups, _rerun_selection); test_benchmark_rounds covers each, and the retried-attempt test fails when _trials joins every execution. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T17:45:23Z"
    details: "Review round 1 (2026-10-11): rounds aggregate in SQL per task version with a 200-row cap and run-group visibility; rerun replays first, keeps the launch's selection mode, refuses a credentialed run to anyone but its submitter and a run still going."
    method: "Read both paragraphs against services/benchmark_rounds.py (_trials, _cells, _round, MAX_ROUND_TASKS) and services/run_groups.py (rerun_request, _still_running, _rerun_selection, launch_record); the new tests in test_benchmark_rounds.py fail on d40ae5fbb."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T17:09:58Z"
    details: "Review fixes (2026-10-11): best overall needs the most scored tasks; a comparison sibling reruns the whole comparison; a stale stored launch is refused."
    method: "Read both paragraphs against benchmark_rounds._round (scored, most, best_mean) and run_groups.rerun_request; test_a_config_that_scored_fewer_tasks_is_never_best_overall and the rerun tests fail on f0faa746d and pass."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T16:57:21Z"
    details: "Rounds read and Run again (2026-10-11): two paragraphs on GET /custom-benchmarks/{id}/rounds and POST /run-groups/{id}/rerun."
    method: "Read both paragraphs against services/benchmark_rounds.py, routers/custom_benchmarks.py and routers/run_groups.py; test_benchmark_rounds covers both. The rest of the note was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T07:11:58Z"
    details: "Round 16: the private save's assurance for unchanged inherited files is qualified. The rest of the note was not re-read."
    method: "Read the sentence against private_versions._changed_files, which compares digests with the base and records no scan result."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:24:40Z"
    details: "Credential check (2026-10-11): a private save checks the files its revision changed. The rest of the note was not re-read."
    method: "Read the added sentence against private_versions.save_private_version and _changed_files; test_a_save_checks_every_file_its_revision_changed and test_an_inherited_archive_does_not_block_editing_or_saving."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T04:02:25Z"
    details: "Push follow moved (2026-10-11): the Private saves paragraph names follow_pushed_version, run by the push route after indexing, and says another org member's push moves nobody else's benchmark."
    method: "Read the paragraph against private_versions.follow_pushed_version and _follow, routers/bundles.py, repoint_members' owner filter, and test_another_org_members_push_moves_no_one_elses_benchmark."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T03:09:17Z"
    details: "Push image bindings (2026-10-11): the Private saves paragraph says a push carries the image bindings its new version still names before repointing."
    method: "Read the sentence against index_prepared_bundle's repoint block (inherit_image_bindings with the new runtime references) and test_a_push_carries_the_images_its_new_version_still_names."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T02:37:10Z"
    details: "Push-only repoint (2026-10-11): the Private saves sentence says only POST /bundles repoints, at any visibility, and imports and publication do not."
    method: "Read the sentence against index_prepared_bundle's repoint_benchmarks flag, its callers in routers/bundles.py, repo_imports.py, forks.py and harbor_dataset_publish.py, and test_only_a_push_moves_the_owners_benchmarks."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-10T22:17:21Z"
    details: "Run readiness (2026-10-10): the Private saves section says a push of the owner's next version repoints their live benchmarks as a save does."
    method: "Read that sentence against index_prepared_bundle's supersede block in services/bundles.py and repoint_members; test_a_re_push_moves_the_owners_live_benchmarks_to_the_new_version fails without the bundles change and passes with it. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:56:22Z"
    details: "Result key (2026-10-11): the launch sentence says the result stays under the launched selection and the next launch submits only runnable picks."
    method: "Read that sentence against custom-benchmark-detail.tsx, lib/held-launch.ts and benchmark-run-launcher.tsx resultKey. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:44:13Z"
    details: "Held launch (2026-10-11): the launch sentence says the launcher keeps the launched selection until the live one moves after the launch."
    method: "Read that sentence against custom-benchmark-detail.tsx and lib/held-launch.ts and its test. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T02:00:00Z"
    details: "Shared task table (2026-10-10): the Benchmark tasks and /benchmarks/custom/{id} bullets say both pages render rows through TaskSetTable and show the run_readiness chip."
    method: "Read the Where it shows bullets for Benchmark tasks and /benchmarks/custom/{id} against benchmark-detail.tsx, custom-benchmark-detail.tsx and components/task-set-table.tsx. The rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "ge-analyze (2026-10-10): the Runs section says a custom-benchmark run's analyses are owner-only; schemas.py renames the analysis reads."
    method: "ge-analyze (2026-10-10): read the new Runs sentence against analysis_facts in services/analyses.py and test_a_run_group_analysis_is_its_owners_alone; the rest of the body was not re-read."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Task orgs: the fork paragraph now says a fork into the caller's own org claims it, read against fork_for_user passing org=user_id and index_prepared_bundle exempting only forks kept in their parent's org; no other passage changes."
    status: pass
  - by: "claude/repo-evals-import"
    at: "2026-10-10T17:40:00Z"
    details: "Repo imports (2026-10-10): custom_benchmarks.py adds replace_owned_tasks, which repository imports use; schemas.py adds the import and repository-benchmark models; the detail page gains the repository panel and My tasks' create form a Repository choice. The Membership and Where it shows sections now say so. Earlier: Attestation only (repo sources, 2026-10-10): schemas.py adds the repo-source request and read models; nothing this note describes changed."
    method: "Repo imports (2026-10-10): read Membership and Where it shows against the diff and added the repository benchmark lines; the rest of the body was not re-read. Earlier: searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists."
    status: pass
stale_after: "2027-09-30"
related:
  - "okf/architectures/run-submission.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/ui-lab-consoles.md"
covers:
  - "services/api/src/ge_api/custom_benchmark_limits.py"
  - "services/api/src/ge_api/schemas.py"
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
(`org = user_id`), which its first fork claims for the caller, since a fork outside
its parent's org follows the org rules (`task-orgs.md`), naming it `<parent>-fork`, then `-fork-2` and so on while a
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
records `forked_from_digest` (a fork stores one new object, its renamed `task.toml`,
plus a manifest derived from the parent's entries; `forks.rewrite_task_name` edits the
in-memory `task.toml` of the parent's manifest tree, so no bundle is copied:
`test_a_fork_stores_one_file_and_a_manifest`), and inherits `accepted` from an
accepted parent only when the fork has no
Skill2Env origin, so ordinary accepted forks retain their approved-source access.
Generated-lineage forks remain private drafts with fresh unapproved origins, even
after parent security approval. Any other parent state starts the fork as `draft`:
a mid-review state has no submission or gate row behind it on the fork. A parent whose Compose the runtime
refuses (published before admission checked it, 2026-10-02) is refused with
`ForkRefused` naming the file and reason before any object is stored
(`test_forking_a_task_published_before_admission_is_a_refusal`).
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

A repository benchmark (`repo_benchmarks`) is moved by its repository's imports: `replace_owned_tasks` appends the import's versions through the owned-version append, then keeps exactly those, in folder-path order, with the same in-place rewrite the reorder uses, all under the benchmark lock. Anything else in it, a fork included, is dropped; an archived one keeps what it held, and archiving frees the repository for a new benchmark. Because the append runs first, the old and new members together count against the 100,000 cap, so a move that would pass it is refused and the benchmark keeps its members.

Fork and owned-version appends enforce the same 100,000-member capacity as full-list edits under the benchmark lock. Duplicate owned-version references already present do not consume capacity; removal makes room for later appends.

`custom_benchmark_tasks` pins each member to an exact `(task_id, task_digest)`
pair by foreign key, in `ordinal` order. Fork admission requires the benchmark owner and `forked_from_digest`. A separate
owned-version append accepts exact task IDs and digests without requiring a fork.
It checks the benchmark owner's task ownership even when an administrator acts,
and locks sorted tasks before the benchmark to agree with private saves.
It refreshes the benchmark under its final lock before checking archived state.
`PUT /custom-benchmarks/{id}/tasks` takes the full list in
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
and a base the caller does not own or that is not private. It is also refused (422) when a
file whose bytes differ from the base version's at that path holds what looks like a
credential, by the upload credential check with no `allow` globs. Files inherited unchanged
are not checked again, which rests on the base having passed the check; a base indexed
before the check existed, or by a path that runs none, carries its files as they were. The
new version lands
as `draft`: docker and gcpbatch run it with no review, while source-image builds,
which run accepted tasks only, stay closed to edited bytes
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
A push of the owner's next version (`POST /bundles`, which `ge push` calls) is followed
the same way (`private_versions.follow_pushed_version`, which the save shares): after
indexing, in the same transaction and so under ingest's identity lock, once the old version
is superseded, whatever that version's visibility. Only the push route calls it: repository
imports and dataset publication index without following, and an import replaces its own
benchmark whole. A version superseded by another org member's push moves nothing: only the
pusher's benchmarks are repointed, and they hold only the pusher's own tasks. Like a save,
the push first binds the new version to the superseded one's images it still names
(`inherit_image_bindings`), so a repointed benchmark runs the digests it ran before.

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
A run over a custom benchmark can carry analyses (`POST /analyses?group_id=`, 2026-10-10):
only its owner or an admin publishes, lists or reads them, and anyone else gets the run
group's own 404, so a private benchmark's reports stay private.

`GET /custom-benchmarks/{id}/rounds` (owner only, the newest 20 groups the caller
may read: their own, or any for an admin, as a run-group read) lines a
benchmark's run groups up as rounds (`services/benchmark_rounds.py`). Each group is
one round; each `trials.evaluation_config_digest` its current-execution trials
carry is one column, labelled by harness, model and effort. The digest leaves the
judge out, so a column lists every judge its trials named (`judges`) and says when
some named none and used their task's default (`task_default_judge`); the judge is
shown and never part of the key. A trial regraded on its own
(`POST /trials/{id}/retry-grading`) keeps its slot's job, so the read also follows a
current execution's trials to their successful regrades, and the cell shows the
regraded score. Each task version is a row, keyed by its task
id, so two versions of one task keep their own cells; its `org/name` lines rounds up
across versions. Trials are joined to each group's current jobs taken once each
(`current_jobs`), since one job runs every attempt slot of its task. A cell is aggregated in SQL per group, task version and config: the
mean reward over its authoritative scored trials (the `pick_reward` rule), the scored
trial count, and the count that scored nothing. A round returns its first 200 task
rows in run order (`MAX_ROUND_TASKS`) with their cells, and `task_count` says how
many it ran. Only those listed tasks' cells are read, joined to each round's own
listed tasks in SQL, so a task another round lists brings no cell here; each column's
mean and scored-task count are summed in SQL over every task it scored. A round's
`running` is true while a current execution of its group has no final status yet
(the runner's terminal status lands first, before results are ingested) or has
failed with a reason the automatic scheduler has yet to decide on
(`run_group_reruns.unsettled_groups`), which is when its scores can still change. The
highest cell per task and the highest column mean are marked best, ties all
marked. Only a column that scored as many tasks as any other can be best overall, so
a target missing on a task, or whose trial errored there, does not win on a mean over
fewer tasks. The page's Rounds tab shows it (ui-lab-consoles.md).

`POST /run-groups/{id}/rerun` (submitter or admin) replays a group: every group
stores its launch (`run_groups.launch_request`: the selection mode and the request's
`run` part), and the rerun submits it again as a new group through the same steps
as `POST /run-groups` (`services/run_group_reruns.py`). The caller's
`idempotency_key` (not blank, 422) is bound to the run or comparison it reruns
before it is stored (`rerun-<sha256 of the source id and key>`), so a retry under it
answers with that rerun before anything else is read, the same key on another run
reruns that run, and a key a first launch used never answers with that launch. A launch
that selected all of its source runs all of it again, members added since included;
a dataset subset runs the same task ids; a custom benchmark subset, even one that
named every member, runs one member per task it ran: that version while it is still
a member, else the newest member of its `org/name`, so an edited task runs at its new
version and a second version of the name never widens the run. A run that stored
credentials, or was given one it did not name (`agent_credential_id`,
`judge_credential_id` on the group), is rerun by its submitter only (403 for anyone
else), and none is rerun while a task of it, or of a comparison sibling, is still
going or awaits the automatic retry decision (409). A comparison sibling reruns the whole comparison, linked again
(run-submission.md). A group launched before the column existed, or whose stored
launch the launch form no longer accepts, is refused (409).

## Where it shows

- **Benchmark tasks**: the rows come from the shared `TaskSetTable` (see
  `okf/architectures/ui-lab-consoles.md`); every row has Fork, and "Fork selected (n)" sits with the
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
  The create form's Repository choice lists the caller's connected repositories with
  no benchmark yet; creating with one links it (`PUT /repo-sources/{id}/benchmark`)
  and starts its first import. A link or start that fails keeps the form, says which
  of the two failed, and links to the created benchmark (`okf/architectures/repo-imports.md`).
- **Benchmarks**: the public catalog only; private collections are neither fetched
  nor displayed here. They remain available under My tasks.
- **`/benchmarks/custom/{id}`**: fields and edit, members (rendered by the same
  `TaskSetTable`, so a member whose task read says `run_readiness.runnable` is false shows
  the reason and cannot be ticked) with move and remove
  kept local until "Save order", the launcher over the selection, the Runs tab,
  and Archive. An empty benchmark says to fork into it, unless the reader cannot edit it
  (archived or read-only), when it says only "No tasks."; an archived one is
  read-only; an archive that finishes after the reader left does not navigate.
  A repository benchmark also shows its repository, Import newest commit, and each
  import with Make current; a finished import rereads the members.
  The launcher mounts on first use and is hidden, not unmounted,
  while the order is unsaved or the selection empty, so its settings survive. A
  subset holds at most `MAX_SUBSET_TASKS` (500), the API's cap. The Runs view
  reads no members, and a same-page `?view=runs&group=` link switches to Runs in
  place (`useUrlView`), remounting only `BenchmarkRuns`, which is keyed by group.
  Member rows render 100 at a time (`MEMBER_PAGE_SIZE`) with Previous and Next;
  the order, the selection (Select every task included) and moves span every page.
  While an archive or a field save is in flight the table and the launcher are held
  with the header. While a launch is in flight the selection and the table are held (the launcher's
  `onLaunchingChange`; the catalog benchmark page holds its selection the same way). The launcher keeps its
  result under the launched selection until the reader's picks next change after the
  launch settles, so a member turning unrunnable mid-launch keeps the result and its link,
  while the next launch submits only the runnable picks.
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

`POST /custom-benchmarks/{benchmark_id}/tasks/append` appends exact owned task IDs in request order under sorted task and benchmark locks. It rejects foreign tasks and archived benchmarks and keeps duplicates once. Skill2Env tasks therefore join an owned benchmark without being forked first. Runtime receipt eligibility remains separate from benchmark membership and publication approval. See [Skill2Env private records](../architectures/skill2env-authoring.md).
