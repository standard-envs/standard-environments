---
type: architecture
title: "Benchmark builder"
description: "A chat that picks public catalog tasks and published Community benchmark members and builds a private custom benchmark on the user's go."
resource: "services/api/src/ge_api/services/benchmark_builder_tools.py"
status: draft
tags: [architecture, plugins, custom-benchmarks]
sources:
  - "okf/architectures/task-qa.md"
  - "okf/datasets/custom-benchmarks.md"
  - "okf/architectures/catalog-search-index.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/benchmark_builder_tools.py"
  - "services/api/src/ge_api/services/task_catalog_search.py"
  - "services/api/src/ge_api/services/task_run_times.py"
  - "services/api/tests/benchmark_builder_tools_support.py"
  - "services/api/tests/test_benchmark_builder_build.py"
  - "services/api/tests/test_benchmark_builder_catalog.py"
  - "services/api/tests/test_benchmark_builder_tools.py"
  - "services/api/tests/test_builder_run_times.py"
  - "services/api/tests/test_task_catalog_search.py"
  - "packages/plugins/benchmark-builder/plugin.toml"
  - "web/src/app/(app)/tasks/build/page.tsx"
  - "web/src/components/task-qa/benchmark-picks-card.tsx"
---

# Benchmark builder

The `benchmark-builder` plugin is a conversational plugin (`okf/architectures/task-qa.md`) with
`evidence = false`. It interviews a user, picks tasks from the public catalog, shows a list, and on
the user's reply builds a private custom benchmark of forks. It stops at a runnable benchmark: its
tool set has no launch, publish, share or delete. In Hub → My benchmarks,
Build with agent opens `/tasks/build`. The link requires write access and
`useChatAccess(BUILDER.name).shown`. With the plugin installed, a writer who
loses launch access can still open saved conversations ([Who may chat](task-qa.md#who-may-chat-2026-11-12)).
The harness, model
and credential come from Settings → Plugins: the starter's own pick on Everyone, the card's on
Admins only.

## Operations

The agent has the one `ge` tool, and the registry rows in `ge_core.conversation_tools` with handler
`builder` go to `BuilderTools`. `Operation.arguments` closes each schema, so a mistyped filter is
refused instead of ignored, and `Operation.role` puts Contributor on `build_benchmark`, which the
broker checks on every call.

| Operation | What it does |
|---|---|
| `taxonomy` | `BENCHMARK_TAXONOMY_REGISTRY`'s axes and terms, which a benchmark's fields take. A benchmark may pick every capability, and the domain `multiple` labels one spanning more domains than its 3 domain slots. Filters take the same keys, but no classified task carries `multiple`, so filtering on it finds only an unclassified task whose legacy domain is literally `multiple` (#1793). |
| `search_benchmarks` | Current public publications, with how many members match, and, on the first page only, under `community` each live published Community label that holds the words or a matching member, with its member count and, when the call filters, the members `search_tasks` would return (`null` otherwise, as for a publication). Each label is counted on its own, so a task in two Community benchmarks counts in both. |
| `search_tasks` | One page of public tasks, the total, and the total per benchmark. A row shows the generated summary when there is one and a compact `metadata` block. |
| `grep_tasks` | The same filters and paging, narrowed by regular expressions over generated metadata. A hit carries the lines that matched. |
| `read_task` | The first instruction, `task.toml` and whole metadata document of a task a search can return, labelled untrusted. |
| `task_times` | How long tasks took to run (see Run times): for `task_ids`, each task a search can return, and the rest under `not_in_catalog`; for one `benchmark` name or Community label, its figures, `timed_tasks` (how many lineages they come from) and then its tasks longest first, agent-timed before `whole_trial`, one `PAGE_SIZE` page per `offset`. Neither or both is a 422, as is `offset` beside `task_ids`, and an unknown benchmark a 404. |
| `show_picks` | Stores the list the user answers. |
| `build_benchmark` | Reconciles the benchmark to that list, up to `FORK_BATCH_LIMIT` forks a call. |
| `chat_state` | The latest list, each pick's status, and the benchmark's state. |

Every operation is unit-tested with no database (STA-269). `test_benchmark_builder_catalog.py` covers dispatch,
task reads, searches, greps, benchmark searches and run times. `test_benchmark_builder_build.py` covers lists,
builds, the chat's state and the build lock. Both run each operation against the fakes in
`benchmark_builder_tools_support.py`: fakes of the store functions it calls, and a session that answers from
queued rows. The store fake appends each fork to the members and applies the order a build sets, so a test
checks the member IDs a build stores, which a later list's page-edit conflict check reads. The session fake's
rollback undoes those member writes, as the database does, so a rolled-back call's conflict names only what
the page changed. It also puts back the chat's stored benchmark, as the ORM's rollback does, so a first build
that rolls back leaves the chat with no benchmark. The fake catalog read returns a public task that cannot run only when asked with
`include_not_runnable`, as the search does. The tests therefore check that a list, a build and a successor
skip such tasks, and that `read_task` and `task_times` still answer them.
The build tests also run `lock_built_benchmark` and `_member_rows` against a session that compiles each statement it
receives, so they check that the chat's benchmark is locked `FOR UPDATE` only when one is built, and that the live
members are read for that benchmark by position and keyed by task id; they do not prove that the lock blocks.
The tests also build a list longer than `FORK_BATCH_LIMIT` through its next call on the same stored list. That call
keeps the first chunk's fork and forks only the pick still to fork. It then orders both forks as listed and
writes the fields, for a new benchmark and for one the chat already holds.
Two SQL-only paths stay untested, the plain read in `_member_rows` and the `FOR UPDATE` lock on the chat's built
benchmark.

## Catalog search

`task_catalog_search.search_catalog` reads members of current publications and of live published
Community benchmarks (`task_access.public_benchmark`), each joined on the pinned digest (STA-91,
2026-11-29). A Community benchmark is named `<name> (Community)` (`COMMUNITY_SUFFIX`), so a dataset
of the same name stays separate, and its members are picked as they are, private forks and curator
edits included. It takes no principal: `public_catalog_task` requires no successor and either
`visibility = benchmark` or `task_access.public_member`, so an admin's own and other private tasks
stay out and an admin sees what an ordinary user would. A task in two benchmarks counts once, under
the first by name. Custom benchmark names are unique per owner only, so same-named published
benchmarks share one label and count together on both search paths. A stale pick names its
successor only when `catalog_tasks` admits it, so a private edit stays unnamed.

A `q` is answered by the catalog search index (`okf/architectures/catalog-search-index.md`), and the
counts and the page come from that one result. Postgres then reads only the page's rows, which is where
`public_catalog_task` catches a task made private since the index was built. A search with no `q` still
runs as SQL: one statement returns the per-benchmark counts and the page, and every filter is a set
Postgres can join instead of a check per task. `taxonomy_match` is one select, because a `UNION`'s output
has no statistics and two filters then planned past 15 seconds.

Each `max_*` filter bounds a `declared_*` column, listed in `LIMIT_COLUMNS`; the bounds are the agent's
numbers and none is written in code. A limit a task does not declare is unknown, so a bound leaves
that task out. The exception is GPUs, where no declaration means none. `no_required_keys` leaves out a
task with an unindexed name list as well. Search excludes tasks failing admission unless asked,
through `admitted_by_columns`, a SQL form of `run_readiness`'s image and accepted branches that treats
a generated task as not admitted. Order is a hash of the task id mixed with a digest of the seed (an md5
when there is no `q`), so a page is a fair sample of its matches and not the newest ingest. A session's
id is the default seed.

The builder reads `task_metadata_documents` (`okf/architectures/task-metadata-documents.md`). Its
searches also read generated metadata, but only a field's value: every document has a `software` line,
so matching line names would return them all for that word. `search_benchmarks` reads the same text
through `search_metadata`, so a metadata-only match counts there too. It passes `q` untrimmed.
A `q` holding no word, only blank characters or NUL, counts as no `q`. A benchmark's name,
organization and description match in their stored lowercase, `datasets.search_text` (STA-938).
Benchmark counts do not apply
admission, so one can exceed what a default `search_tasks` returns when a member fails admission. The
dataset listing page leaves that flag off. `grep_tasks`
adds `patterns` to the same filters: each is a case-insensitive regular expression run newline-sensitive,
so `^mcp_servers:.*slack` holds to one field, and all of them must match. `\b` and `\B` are rewritten to
Postgres's `\y` and `\Y`, because Postgres reads them as a backspace and a backslash and the usual
spellings would find nothing. A pattern
Postgres cannot compile answers 422 with its reason, checked in a savepoint so the chat's transaction
survives. Each statement of a grep runs under `GREP_TIME_LIMIT_MS` (30 s), set in a savepoint and put
back after it, so the rest of the turn keeps its own setting; one past the limit answers 422 naming the
patterns. Postgres only backtracks on a back-reference, so that is what reaches the limit: three took
9.5 s over all 152,842 real records and four passed 30 s, while an ordinary pattern took 0.71 s at most
with no index. The page is `PAGE_SIZE` rows from `offset`, the same as a search's and a benchmark search's
(`test_a_grep_pages_its_patterns_under_the_shared_filters`, `test_a_search_page_carries_its_filters_seed_and_next_offset`,
`test_a_later_benchmark_page_lists_no_community_labels`). A grep uses the trigram index on
`search_text`, because `regexp_match(..., flags="i")` renders as `~*`, the operator `gin_trgm_ops` serves.

A tool call the API takes too long to answer is reported to the agent once and never sent again, and
the route cancels the handler when the broker goes away, which cancels its query. A connection failure
still counts as an API that is away, as during a deploy.

## Run times

`task_times` (STA-90, 2026-11-30) reads per-trial times the metric registry already stores in
`trial_metric_values`: `agent_execution_seconds` first, and `wall_seconds`, labelled
`whole_trial`, only for a task none of whose counted runs has agent time
(`task_run_times.TIMINGS`). A task's runs are those of every task whose fork lineage starts at
the same `org/name`: `forked_from_digest` is followed up to a task with none, or one naming no
row, since the column has no foreign key. So every version, every fork, edited or not (Dave,
2026-11-30: "i am using the updated versions"), a Community member and the builder's forks of it
pool one set of runs and answer alike. Trials are read only for the families
`_descendants` finds below the asked tasks' roots (`ix_tasks_forked_from_digest`,
`ix_trial_outcomes_family`): on production that day a one-task call fell from 1.0–1.25 s to
0.09 s warm, RandomBench's 362 tasks from 2.1–2.5 s to 1.0–1.3 s. On 2026-11-30, 9,582 of the 9,719 fork trials in
production were visible, 6,118 of them RandomBench's.

A run counts when the builder's audience could read it with no principal: its stored keys
(`run_list_keys`) hold one of `run_visibility.account_run_keys()`, the keys every non-operator
account holds (`audience:public`, `audience:signed_in`, `bench:open`). Callers may also pass an
explicit `run_keys` sequence to `task_run_times` to restrict aggregation to a narrower audience
as the [search metrics rollup](../adrs/adr-0120-public-task-score-adapters.md#audience-separated-search-metrics-rollup)
does for public results. The benchmark builder leaves `run_keys` unset so its
default stays `account_run_keys()`. An owner-only, unshared
or draft run, a purged job, an attempt a retry replaced (`agent_receipts.replaced_by_retry`, as
graded-run counts apply it), a regrade's extra trial (only `authoritative` trials count), a
`void` trial, a platform (`system`) failure and a trial marked `owner_only` are left out; run
keys are stored per job, so a hidden trial inside a shared run is excluded on the trial itself.
The root trial's own job must be unpurged too, so a regrade does not bring a purged run back,
and a failed regrade, which stays `authoritative` beside the run it graded, does not count that
run twice: each `root_trial_id` counts once, under its root trial's own task, even when the
regrade graded a newer version (69 of 474 on 2026-12-01). A no-answer counts only when its agent produced
output, as `answered_or_worked` scores it. A counted run is timed by its `root_trial_id`, the
trial its agent ran in: a regrade moves the grade to a grading trial, and on 2026-11-30 309 of
production's 474 authoritative regrade trials carried no agent time. The
`trial_agent_worked` view supplies the root trial's output flag for failures,
unscored attempts and no-answers. A timeout after real work is a long run, while
`agent_no_model_calls` or a failed image build says nothing of the task.
A task answers `runs`, `median_seconds` and `p90_seconds`
(`percentile_cont`, to a tenth), `timing`, and its declared agent timeout; with no counted run
it answers `runs: 0` and no figures. A benchmark's figures are the median and p90 of its
lineages' medians under the first timing any task has (`benchmark_run_times`), interpolated as
`percentile_cont` does, each lineage once, so two members forked from one task do not count its
runs twice; `timed_tasks` says how many lineages that is. Whole-trial time adds setup (on GCP
Batch it is the agent VM's window, without grading), so the list ranks agent-timed tasks first
and never orders one timing against the other. The eval world's snapshot holds no runs, so it
answers every task untimed.

## The list and the build

A list is a `task_qa_proposals` row of kind `benchmark_picks`: `changes` holds the picks with their
digests, `experiment` the benchmark fields, and `result` the build record. Showing a list marks every
earlier one `replaced`. The approval and experiment routes return 404 for it.

`show_picks` refuses what the benchmark form would, through `CustomBenchmarkWrite`, so a list can never
build a benchmark its own page cannot save. For a chat whose benchmark still exists, `show_picks` and
`build_benchmark` check it through one helper (`BuilderTools._editable`) and give the same `archived`
or `published` refusal (`archived` covers a pending deletion too), so no list is stored for a benchmark
that is published, archived or being deleted. A delete clears the chat's `built_benchmark_id`.
`show_picks` then stores a list that keeps no member, which builds a new benchmark, and answers 422
`Not members` for a list that keeps any. `build_benchmark` answers `deleted` for a list that had
started building or that keeps members.

`build_benchmark` refuses a replaced list and a list stored in the active turn. Every turn is one user
message, so an earlier turn proves the user replied after seeing it. The server cannot read what the
reply means, so the skill tells the model to build only when the user says in words that the list is
what they want, and to treat a change, a doubt or a question as no. A pick counts as built when the origin digest a member follows equals its digest
(`task_reads.followed_origin`: its `forked_from_digest`, or a newer origin version an Update
recorded the member already holds), so a repeated call forks only what is missing. Each chunk re-applies the catalog check through
`catalog_tasks`, never `runnable_to`, which is true for every task for an admin. When nothing remains,
the members are put in the list's order with its `keep` members after them, each once, a member on
neither is dropped, and the fields are set. A dropped member's fork stays in Hub, and its runs are not returned: this save has no return step (`return_removed_forks` runs only on `PUT /custom-benchmarks/{id}/tasks`, `custom_benchmarks.py:712`), so `POST /forks/{id}/return-runs` returns them. A list carries
every field, so only the ones it changed from what this chat last wrote are set; a field it left alone
keeps whatever the page holds. A retry of `show_picks` must repeat the call exactly: the same
`request_id` with a different list is a 409. The card shows every field the list writes, in the labels the benchmark page uses. A list orders what it picks, and members it only keeps stay in the page's order. A pick forks its task again over an edited fork, unless the list keeps that edit. A member is unedited (`fork_lineage.unedited_forks`, which run returns share, see `okf/datasets/custom-benchmarks.md`) when every version of its line has its own `forked_from_digest` (a first fork followed by updates to distinct parents) and no version of the line has a `source_draft_revision_id`, which a fork saved from an edited draft carries from version 1. A save, push or [mixed update that retains a restricted parent](../datasets/custom-benchmarks.md) repeats the parent digest. So a member updated to the picked version with no edit counts as built, and a member whose update kept an edit, including an edit its first version was saved with, is forked again (no test checks this lineage rule; `test_a_pick_held_by_an_unedited_or_kept_member_is_not_forked_again` checks only that the build skips a pick such a member holds). An edited fork whose Update later took the origin's copy of every file still counts as edited. A kept member whose Update found it already holding the picked version writes no version, so its lineage stays; it follows that version through `fork_catchups` and stands for the pick as a member updated with a kept edit does (`test_a_kept_member_caught_up_to_the_picked_version_is_not_forked_again`, deleted in STA-107). A deleted version keeps its number, so the line then holds fewer versions than the member's version, and the lineage alone cannot show what the deleted one held. Such a member is judged by its files instead: it is unedited only when no surviving version came from a draft, the surviving lineages are distinct, and its files equal those of the origin version its own lineage names, not the one a catch-up later moved it to, under the merge Update uses (`fork_updates.holds_origin_files`, a merge whose base and target are that origin, where any file with a `source` is an owner edit). An origin the user cannot open, a missing, damaged or unbuildable bundle or any file difference counts as edited, so the pick forks that task again unless the list keeps the member (untested since STA-107 deleted `test_fork_lineage.py`). Only such a member reads storage, about ten calls through the storage port for one member; a whole line is decided by one SQL select. The member eligibility query binds candidate IDs as one UUID array, rather than one SQL parameter per member. Each pick stores `required_keys` from the task itself, and
the card names them, so what a list needs does not rest on the agent's reason.

| Result | Meaning |
|---|---|
| `building` | `remaining` is above 0; call again. |
| `built` | Nothing remains. `refused` and `stale` name what was left out; a stale pick names the version at the end of its chain, the only one a list accepts. |
| `refused`, `not_confirmed` | The list was stored in this turn. |
| `refused`, `replaced` | A later list exists; `latest` names it. |
| `refused`, `name_taken` | The owner has a live benchmark of that name. Nothing is written. |
| `refused`, `archived` or `deleted` | The benchmark cannot take edits. |
| `refused`, `published` | The benchmark is published. This call writes nothing, and forks that earlier calls added stay; `detail` says it changes on its page. |
| `refused`, `nothing_left` | No task on the list can be added, so nothing is written; `picks` says why. |
| `conflict` | The members moved on the page. Nothing is written. |

A fork-creation policy runs once per `fork_for_user` batch. A build that creates a new target benchmark asks it once only after `_missing` and `catalog_tasks` show a catalog-eligible missing pick: it creates the benchmark with the checked organization and passes that decision into the first fork batch. An all-stale list returns `nothing_left` without asking the policy or creating the benchmark, and a stale-only chunk before later picks stays `building` without asking or creating it. When a parent's own `ForkRefused` drops it, `_fork` retries the remaining list as a new batch and asks the policy once for that retry. The policy must be a side-effect-free decision or idempotent per call. A policy refusal (`SpendRefused`), when a forkable pick exists, is not a `refused` result and does not drop a parent or retry: `build_benchmark` rolls back any new benchmark and re-raises, `BuilderTools.call` answers HTTP 402 without exposing an amount, and no partial build is recorded.

A `conflict` returns what was added and removed since this chat last wrote, and the live set's
`member_digest`. The same stale-save refusal guards `PUT /custom-benchmarks/{id}/tasks`, and
`fork_for_user` applies it under the benchmark lock through `expected_task_ids`, which a build sets to the
members it read (`test_a_build_forks_into_its_benchmark_against_the_members_it_read`). The agent answers with
a new list that keeps or drops those members and passes the digest as `settles`. The list stores each
kept member's name and the card shows it, so the user confirms everything the build leaves in; a further page edit
is refused again.

A builder write locks the benchmark before the session row, because a deletion holds the benchmark
while that foreign key writes the session row. Before the benchmark, `build_benchmark` locks the task identities of its list's
next chunk, the first `FORK_BATCH_LIMIT` (50) picks still to fork in list order, and the fork names `forks.fork_names` gives them, in one (org, name) order (`lock_built_benchmark`, through `bundles.lock_task_identities`; `test_a_build_locks_its_next_chunks_parents_and_their_fork_names`), the identity-then-benchmark
order a version push, `task_deletion.lock_versions` and a page fork keep; locking the parents alone would cross a page fork, which takes a
fork name before its parent when the user sorts first. One helper (`_missing`) says which picks are still to fork, for the lock and the build alike:
neither settled in `result.picks` nor stood in for by an unedited or kept member, so a list over a built benchmark locks the picks it adds,
and a long list never holds more than one chunk's identities. A pick that left the catalog after the list was shown still has its planned fork
name locked. A live pick of the same name is planned beside it as `-fork-2` and becomes `-fork` once the build drops the stale pick; both
names are locked, so it still forks inside the lock (`test_a_stale_pick_keeps_a_live_namesake_inside_the_lock`, deleted in STA-107). The lock hands the build its file verdicts for members whose line lost a version
(`BuildLock.files`, true or false), so one call reads such a member's files once, edited or not (`test_a_build_reads_a_lost_version_members_files_once`, deleted in STA-107 with `test_fork_lineage.py`). It then reads `built_benchmark_id` again before locking the benchmark: two builds in one message run in parallel,
and one that waited on the other's identities would otherwise take the session row before the benchmark the other made. The lock reads members
without a lock, so a page edit, a parallel build or a page fork taking a planned name before the benchmark lock can leave the build's chunk outside
the locked set; `fork_for_user(within=)` then fails the whole call with `ForkSetChanged` (422 saying "changed; build again", nothing written),
and a retry locks again from the state as it stands. A
malformed `list_id` is a 422 (`test_a_build_lock_refuses_a_malformed_list_id`), and the pending ids go as one array bind. A fork into a benchmark (`fork_for_user`) and a build each project the scores
their forks queued (`project_before_locks`, the benchmark named as an owner) before `append_forks` and `set_member_order` mark the
benchmark's boards, so a score-family or board-owner lock is never asked after a mark (stage order in analyze-board.md). The
benchmark it creates is not marked at creation (`create_custom_benchmark(mark=False)`); those marks come after the forks.

`task_qa_sessions.built_benchmark_id` is `ON DELETE SET NULL` and the list keeps the id it built, so a
delete leaves the chat and its card says the benchmark was deleted. A list that keeps members of that benchmark is refused as `deleted`, since they went with it. A new list then builds a new
benchmark, and its forks take the next name (`-fork-2`), since the earlier forks stay in Hub.

## Evals

`okf/architectures/benchmark-builder-evals.md` runs this skill against a frozen catalog and a simulated
user; `packages/plugins/benchmark-builder/se.toml` makes the set editable and runnable from the Prompts
tab.

## Starting

Opening the chat queues the runtime when the conversation is idle or failed
(`POST /task-qa/sessions/{id}/open`, one call when the conversation mounts). A queued,
starting or running chat is left as it is, and the launch switch still refuses. Since
STA-950 an open, a create and a message that would start the runtime also read the prepaid
launch gate and answer 402 for an enrolled prepaid organization with no credit left
([Task QA](task-qa.md#compute-usage-metering-2026-10-18)). The open
writes no chat event; the page shows a refusal. The page does not ask again if the
runtime later goes idle; the next message starts it. Creating the chat still queues it
at create. Task QA does not use this open.

## Rules users see

- Opening the chat starts the agent, so the first message does not wait for it to start.
  A chat that is already running is left running. If it later goes idle while the page
  stays open, the next message starts it again.
- A chat message creates a private benchmark and its forks only after the user says in words that
  the list is what they want; any other reply gets a revised list. There is no confirm button.
- Grep cannot find a task with no generated metadata, including a new version of a public task until
  the next import. Ordinary search still returns it, with its author's summary and no `metadata` block.
- Several words in `q` find tasks holding all of them, in any order. Before, the whole string had to
  appear as one phrase.
- A search that times out is reported to the agent and not retried, in every builder chat on every
  harness, since the broker enforces it and none of it reads the lane.
- If an API container has no usable index, a search says it is unavailable instead of scanning the
  database.
- A grep that runs past 30 s stops and tells the agent which patterns did it, in every builder chat on
  every harness, since the broker tool enforces it and none of it reads the lane.
- A search result shows the model-written summary when one exists. It can be wrong, and the agent
  is told it is untrusted. Every builder chat on every harness gets this; none of it reads the lane.
- Asked for long, short or quick tasks, the agent ranks by measured run time. Only runs every
  signed-in user can see count, so admins get the same figures; a task with none says so and gets
  no guessed number. A task's times pool every version and fork of it, edited or not. Purged,
  replaced, `void` and platform-failed runs, and failures with no model output, are left out. This holds
  in every builder chat on every harness, since none of it reads the lane.
- The list shows first, even when the first message is a complete brief.
- A build writes the last shown list exactly; any change needs a new list and another confirmation.
- A benchmark that is published, archived or being deleted takes no new list and no build from chat,
  for admins too; a published benchmark changes on its page, not in chat. The refused call writes
  nothing, and forks that earlier calls of a build added stay. This holds in every builder chat on
  every harness, since the broker tool enforces it and none of it reads the lane
  (`BuilderTools._editable`).
- The agent picks public catalog tasks and members of published Community benchmarks only, for
  admins too. A Community benchmark is searchable shortly after it is published, and drops out when
  it is unpublished, archived or being deleted. A member its owner replaced with a newer version
  is left out, since the catalog reads only unsuperseded tasks, though the published benchmark
  still runs it. Same-named Community benchmarks show as one entry. Grep cannot find a member with no generated
  metadata; ordinary search still finds it by name, summary and labels. This holds in every builder
  chat on every harness, since none of it reads the lane.
- An admin sets who may use the builder in Settings → Plugins: Everyone, Admins only (what it is
  until an admin saves it) or Off. On Everyone each user's chats run on their own saved pick, and
  with none saved the page shows Set up. This holds for every harness on every lane, because the
  access check never reads the lane.
- Admins see every user's builder chats under Recent conversations on that page, each named by
  its owner's saved name ("Unnamed" when none; since #1494, never the account id), and can download
  the native log and ATIF trace each kept. Those files hold the chat's prompts, answers and tool
  calls; its page, history and export stay its owner's.
- A task failing admission is never picked. A task naming a required key is picked only after the user
  accepts that, which the skill asks and no server check enforces.
- Builder chats keep their own history apart from Task QA, keyed by plugin in the session list and the
  browser's last-conversation pointer. Every lane's harness behaves the same, since none of this reads
  the lane.

The skill's questions and the goal's link are in `packages/plugins/benchmark-builder/`. The closing link
starts at the path, since the agent does not know the site's address, and sets `leaderboard_sort`; results
stay per run group. The card is the only copy of the list, so the agent does not retype it in its message.
