---
type: architecture
title: "Prepared task and trajectory reads"
description: "Derived Postgres display content, bounded playback reads, and optional Zero authorization."
resource: "services/api/src/ge_api/services/trial_display.py"
tags: [architecture, performance, transcripts]
status: draft
sources:
  - "services/api/src/ge_api/services/task_display.py"
  - "services/api/src/ge_api/services/task_config.py"
  - "services/api/src/ge_api/services/display_limits.py"
  - "services/api/src/ge_api/services/display_purge.py"
  - "services/api/src/ge_api/services/trial_display.py"
  - "packages/ge-cli-core/src/ge_cli_core/job_history.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
  - "services/api/src/ge_api/routers/trials.py"
  - "web/src/data/trial-stream.ts"
  - "services/api/src/ge_api/services/transcript_projection.py"
  - "services/api/src/ge_api/services/trace_metrics.py"
  - "services/api/src/ge_api/services/display_preparation.py"
  - "services/api/src/ge_api/services/actor_metrics.py"
  - "services/api/src/ge_api/services/actor_parts.py"
  - "services/api/src/ge_api/services/agent_files.py"
  - "services/api/src/ge_api/services/team_hub.py"
  - "services/api/migrations/versions/20261229_trial_actor_metric_projections.py"
  - "services/api/src/ge_api/services/worker_wakes.py"
  - "services/api/migrations/versions/20261105_display_queue_wakes.py"
  - "services/api/migrations/versions/20261130_keep_display_transcripts.py"
  - "services/api/src/ge_api/db/tables/display_projections.py"
  - "services/api/src/ge_api/services/sync_reads.py"
  - "web/src/components/read-intent-prefetch.tsx"
  - "web/src/data/hooks.ts"
  - "web/src/data/task-preview-query.ts"
  - "web/src/data/task-preview-recovery.test.tsx"
  - "web/src/data/prepared-display.ts"
  - "web/src/data/prepared-display-hooks.tsx"
  - "web/src/lib/zero-reads.tsx"
related:
  - "okf/architectures/run-submission.md"
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
  - "okf/architectures/trace-data.md"
depends_on: []
implements: []
supersedes: []
---

# Prepared task and trajectory reads

Task workspace reads reuse verified instruction, configuration and criteria from
Postgres when the task digest, archive digest and projector version match. The API
still evaluates current caller permissions and mutable workspace gates on every read.
A cold workspace read can prepare and store content from the original bundle.

`GET /trials` rows carry the job's status under the same `board=True` job rule as trial
detail, whether an analysis is running, and whether the job's analysis history read is served
([ui lab consoles](ui-lab-consoles.md), Runs).

Ranked task links opt out of both route and data prefetch.
On other same-origin task and trial links with a UUID, moving the pointer over a link,
focusing it or touching it warms the viewer’s reads. Scrolling rows past a still
pointer does not. A swipe that begins on a link warms it at `touchstart`.
Moving a finger across links starts no further reads. A task warms the workspace,
a trial warms detail and root trajectory metadata, and both preload their display
when Zero is available (STA-1294).

Standalone trial detail adds a task navigation target only when the viewer can read
the trial's exact task version (STA-885), and adds `readable_job_id` in the same
target query only when the viewer passes job-detail authorization (`job_readable_to`
with `board=True`, STA-997). Open task requires a settled detail read with a positive
target, and `TrialRunAnalyze` skips `GET /jobs/{job_id}` whenever `readable_job_id` is
absent or null. The retained task and job references, rewards and transcript use
existing trial authorization. Activating Open task rechecks trial detail before
opening the workbench.

A grading replacement's workbench target comes from the replacement job's
opted-in detail, which checks that job's task even when it grades a version other
than the trial's original. The protected action re-reads that detail on selection.

The verifier's declared grading method comes with its rewards read on
`include_declared_grading_type` (STA-943), which reads `task.toml` only for a task
the viewer may read; the browser no longer requests `GET /tasks/{id}/file` for it.


The schema guard permits the prepared task `document` and trial `metadata` JSON
columns; SQL queries relational identity and revision fields rather than JSON fields.
Preparation serializes task content and bounds and scrubs trial metadata. Task reads
validate criteria only; instruction, TOML and trial metadata have no whole-document
read-time validation and come directly from the stored projection.

Completed trajectory playback stores scrubbed metadata separately from ordered ATIF
steps. A normal step fits one chunk; larger steps use ordered fragments, each no more
than 128 KiB of UTF-8. The browser requests eight chunks at a time and renders complete
steps as they arrive. The root trajectory, retained step trajectories and each
member's `agent/<member>/trajectory.json` (of the trial or of one of its steps, enabled when
`trial.agent_name == "team-harness"` or persisted `TrialTeamMember` rows exist via
`trial_artifacts.trial_is_team`, never solely from unverified raw payload metadata) use the same
contract.
The CLI, Git importer and playback reader share the path matcher. A retained
root, step or member trajectory can identify an incomplete trial by itself.
The artifact API pages local and stored catalogs by step or member. Each request
checks visibility, selects at most 1,000 groups plus one lookahead by path digest
and stats only the selected groups and first-page trial files. For the first page the
API reads each output archive up to `MAX_OUTPUT_ARCHIVE_BYTES` from start to end, to name
its members, and names a larger one without reading it. It also reads the first 8 KiB of each
loose output over `MAX_OUTPUT_MEMBER_BYTES` that is within its read bound, to tell whether it is
text. With
`outputs=false` (default true) it lists no output file and reads no output manifest or
archive (2026-12-25, STA-1602). With `task_log=true` (default false) the first page also lists the log the trial's
task names, as a `task-log` trace, and the read and download routes serve it with the same flag; a lane outage on the
optional log tree omits the `task-log` row so available traces still list while a direct read or download of that log
still answers 503 (2026-12-25, STA-1624,
[What a team run shows](ui-lab-consoles.md#what-a-team-run-shows-and-the-file-each-view-reads)). A step's files
travel together. The cursor contains a digest so it does not echo masked paths.
The caller sends the X-Next-Cursor header value as the next cursor query parameter,
even after an empty page. A missing header ends the listing. The browser joins
those pages for the trial and workbench. Preparation streams member candidates. Stored member and step discovery
share a single pass. Local and stored trajectory listings include every
discovered step regardless of step count. A combined trajectory read keeps
its existing 1,000-step limit. Only the page of groups already selected is sorted by member path.
A named step, report or seat uses its own path with the same masking and
file checks. A root alias needs only the first step. Report listings stream
local directories or match registered filenames in the stored manifest. A team-only source revision
lets backfill discover members of older trials: `team-members-v1`, or `v2` when the stored result
has step records, applied when `trial.agent_name == "team-harness"` or persisted `TrialTeamMember`
rows exist (`trial_is_team`; `display_preparation.backfill_display_jobs` batches a page's
ids through `trial_artifacts.trials_with_team_members` with one `uuid_array` `ANY` bind). That
revisits previously prepared `team-harness` trials with steps and previously prepared
custom-launcher trials with persisted `TrialTeamMember` rows (single-step or multi-step) when
opened or backfilled, while single-agent trials without persisted seats keep their revision
(2026-12-24, STA-1673). A preserved root stays readable
while a request for a missing member queues preparation. Once the root is current,
a missing member returns `artifact_absent` when no preparation is active.
Live runs keep their streaming path, and a page that followed one makes no prepared read for its stored trial
while the stream's steps stand in for the stored ones ([Transcript when the run ends](ui-lab-consoles.md)).
Preparation caps each source and serialized artifact at 64 MiB and each artifact at
4096 chunks, and retains at most 128 MiB of prepared metadata and chunk content per trial.
It checks native source size before folding, checks complete input before scrubbing,
scrubs one complete step at a time, and inserts at most 32 chunks per batch.
Scopes that exceed a preparation limit publish `unavailable` with `display_limit`;
they are never truncated, and retained original files remain downloadable. A source the
artifact reader refuses before those checks (over its own 512 MiB bound, unsafe, unreadable or
not valid JSON) never reaches them and publishes the generic `unavailable` with
`trajectory_absent_or_refused`.
An absent step stays pending while the trial's preparation request is active;
only a completed preparation can establish that the step artifact is absent. The
trial page re-reads a pending preparation when its projection row is written (a
`trial:` live event, `okf/architectures/live-events.md`), never on a timer. A re-read of
it that answers 404 is a refusal, so a heartbeat does not ask again; the next `trial:` event
still does.

A durable database queue leases preparation to a serial control-worker consumer.
The display consumer is supervised by the worker: unexpected cancellation or
completion fails the worker, and shutdown observes its outcome before propagating a
failure (the comparison consumer that shared this supervision was removed on 2026-10-28).
Publication, terminal ingestion and source changes enqueue work. Preparation publishes
one complete revision atomically. It releases its database connection before it lists
the trial's artifacts or extracts any step in a projection slot, so no transaction or
lock is held while it waits for a slot (2026-10-28). Queue generations preserve an update that arrives
during a lease; expired leases can be retried. Five failed attempts leave a visible
failure state until re-enqueued, without deleting an already `ready` projection.
Uploaded lane playback shares the transcript projection slots. Its read and
cancellation sequence is documented in [Uploaded trace data](trace-data.md).

### Seat and step metrics (2026-12-29, STA-1839)

The same preparation stores each seat's and each step's metrics in `trial_actor_metric_projections`, for a trial
with rows in `trial_team_members` or with step results. Any other trial has none, and one that no longer has seats
or steps loses its rows when it is next prepared from a new source.
`extract_playback` shows each seat's and step's document to `ActorPass.observe`, so a trajectory is decoded once
for both. One whose saved playback is already current is read for its metrics alone, and its display row is not
written. After the last trajectory, `actor_rows` builds the rows in one more projection slot, with no
database connection held. It lists the trial once (`list_agent_files`), then reads the hubs' logs and the CLIs'
session files. The rows are saved in one transaction, 500 to a statement, if the trial's source and queue
generation have not moved.

| `kind` | `phase` | `actor` | Holds |
| -- | -- | -- | -- |
| `seat` | empty | seat | the seat over the whole trial |
| `phase` | step | empty | one step, of a team or of a lone agent |
| `step_seat` | step | seat | one seat in one step |

A trial has one `seat` row for each seat in `trial_team_members`, and one for each other seat that its files or step
results show. It has one `phase` row for each step, and a `step_seat` row for each seat of the trial that worked, or
may have worked, in that step.

One rule says whether a seat worked in a step, `StepRecords.activity` in `ge_core.harbor.team_evidence`, described in
[run outcome classification](run-outcome-classification.md). Its `counts` is true for a seat with a readable trace, or
with requests or tokens in `usage.json`; for one whose lifecycle or result record lets it have called a model; and for
one with no such record that a message names. A seat that `model_calls.json` shows a call of also worked. A script, a
seat with no task and a failed start get no `step_seat` row, unless one of these logs shows a call or the table below applies.

A log that is missing or cannot be read hides a seat's work, so on every lane these seats count as having worked. One
that left nothing else in the step has a `step_seat` row with no figures there, and no total:

| In the step | Seats that count as having worked |
| -- | -- |
| `lifecycle.json` or `usage.json` is there and cannot be read, also when the budget below is spent | every seat of `trial_team_members` |
| Hub logs are there, but not both of those two | each seat of `trial_team_members` that neither they nor the step's result name |
| A seat left a trace, readable or not, or a session file | that seat |
| `messages.json` is there and cannot be read, also for want of budget | each seat whose answer it can change |

`messages.json` is read only in a step where it can change the answer for a seat, with the nearest one before it, whose
messages it repeats (`PartReader._idle`). `hub_seats` finds these seats: it asks the rule as if no message named the
seat, as if it had got one, and as if it had sent one. When the earlier log cannot be read, a repeated message counts as
new.

A seat's total in `trial_team_members` can differ from the one here in two ways. Ingest takes a hub log that is missing
or that it cannot read as saying nothing, so a seat can have a total there and none here. And ingest leaves out of a sum
only the steps where the seat's state is `unassigned` or `startup_failed`, so one that is a script in a step, or whose
launcher never started it there (`not_started`, `not_installed`, `assigned` false), can have a total here and none there.

A trial with more than 1,024 seats in that table, or more than 1,024 steps in its result, gets
no row on any lane, the limit that the retained metadata has for steps (`_MAX_RETAINED_STEP_ENTRIES`). The rows that an
earlier import of it left are deleted. When only folders bring its seats past 1,024, the `seat` rows are those of the
table alone. When only folders bring its steps past it, the steps of the result keep their `phase` rows, no `step_seat`
row is stored, and each seat's row has no figures. The same holds when the listing alone spends the budget below.

- Seats are read from the trial's own `agent/` folder. When a step's traces or logs hold a seat, or a step's
  result names one, that folder is left out and a seat's row is the sum of its steps. A figure needs every step
  that has a `step_seat` row for it: one unreadable step leaves the whole unknown, and the other steps keep their own rows.
- A step's tokens, cost and times are Harbor's own (`agent_result`, `agent_execution`, `verifier`). Tokens and a cost
  that Harbor did not record come from the lone agent's trace, or are the sum of the step's seats. A cost of Harbor's
  that equals the estimate its CLI sealed goes in `estimated_cost_usd`, also when its calls have a price that differs.
  `wall_seconds` runs from the agent's start to the verifier's end. `score` is picked from the step's own dimensions in
  `trial_rewards` as the leaderboard picks it (`pick_reward`): its `reward`, else the highest.
- A lone agent's calls are priced by the rates frozen with its job: its own-key route's, else those of the
  admitted model, picked as `estimate_retained_cost` picks them. They have no fee for a request, which the
  trial's own estimate leaves out too.
- `cost_usd` is set only when every call has a recorded amount, and `estimated_cost_usd` only when every call
  has a recorded amount or a price. `priced_calls` and `total_calls` count them, and a partial sum is kept in
  `document.metrics.known_cost_usd`. A turn that states an `llm_call_count` counts as that many calls. A count too
  large for its column, or a sum too large for a number, is stored as unknown, and so are both counts of a seat with
  no readable trace that the call log does not name, and of a recorded amount when no call was read.
- A count of reasoning tokens, truncated turns or tool errors is stored only when every turn or call recorded it,
  since the boards leave a partial value out. `document.metrics` keeps the partial count of the first and the last,
  with how much it covers.
- `document.metrics` of an `available` row also has `commands_total`, `skills_used` and `mcp_servers_used`, taken from
  the metric registry (`_document_figures`), so a board reads three numbers and opens no map. A skill or server used in
  several steps counts once (`_merged_document`). The last two are null where `skill_calls` or `mcp_calls` is.
- The stored `document` is a summary of at most about 1,400 bytes of JSONB (`MAX_ACTOR_SUMMARY_BYTES`), so a whole row
  stays under PostgreSQL's TOAST threshold of about 1,996 bytes. `_compact_actor_document` drops `trace_steps`,
  `commands` and `tools`, and `trace_metadata`, `skills` and `mcp_servers` when they do not fit. Metrics that do not fit are cut to the
  five that the boards read and the session's first-token pair, which the score drain shows again when a
  seat's gateway calls are gone.
- A seat's session files give its first-token times, and so do a lone agent's in a step, pooled over the seat's
  steps before the percentiles are taken, also when the trace beside a session has no call. One session that
  cannot be read leaves the pair empty. A team step has none, since its seats can run several models. Pi saves no
  first-token event.
- A seat's tokens and cost come from its own trace, and from its hub's `usage.json` where the trace lacks them, by
  the rules that fill `trial_team_members` (`seat_tokens`, `seat_recorded_cost`). When neither recorded the whole
  cost, each call that the hub logged for the seat in `model_calls.json` is priced, else each turn of its trace at
  its own time. With no call to price, the hub's sum over the calls that it priced is kept as a part. Last comes the estimate that the seat's CLI
  sealed, which stays in `estimated_cost_usd`. A log that is not whole is left out.
- A call that the hub refused (a status of 400 or more), or that names no model, has a row in `model_calls.json` and
  costs nothing, so it takes no price from the others. When the hub counted more requests than the log has rows, the
  missing calls have no price, and the seat has no whole cost. When the hub recorded a whole cost and no number of
  requests, `priced_calls` and `total_calls` are those of the log or of the seat's trace, whichever has more.
- A seat's `wall_seconds` is the time from its launch to its exit in `lifecycle.json`, added up over the steps that it
  worked in. One of these without both times leaves the total empty. In a trial without steps it is that of its one launch.
- One preparation reads at most 128 MiB of hub logs and session files (`READ_BYTES`): the `usage.json`,
  `lifecycle.json` and `model_calls.json` of each step, then the message logs, then the sessions, a step's in the order of their names. The listing counts too (`agent_paths`): 16 bytes for each name
  under `agent/` and `steps/`, charged before the next one is read, and on a local disk 512 more for a folder. There it
  follows no link and stops 16 folders deep, as the run folder does. A listing also counts as one that
  spends the budget when it finds more than 65,536 hub logs and session files (`MAX_LISTED_FILES`), on any lane. A file
  counts as at least 64 KiB, and pricing a logged call as 1 KiB. Past the budget, a session or log counts as one that
  cannot be read. One file may have 64 MiB (`MAX_METRIC_FOLD_BYTES`), and the lifecycle, usage and message logs also
  have the limit on a trajectory's structure (`MAX_TRAJECTORY_STRUCTURE`).
- LiteLLM's bundled list prices a call before OpenRouter's flat one does. No list prices a call of a model that
  the first one knows when the call lacks what its rates need: a cached or written count that has its own rate,
  the prompt of each request when their sum passes a long-context limit, or the time of an off-peak price where
  the vendor's registry row has no price either. A seat's own frozen route is used before both lists.
- Each kept document is masked with the run's own scrubber first. A trial's documents may add up to
  `MAX_TRIAL_BYTES` (128 MiB), of which each seat of each step takes 4 KiB first (`PAIR_BYTES`). When these do not
  fit, no `step_seat` row is stored, a seat's row has no figures and a step's row has Harbor's.
  Each trajectory is priced as it is read, so none of its calls stay in memory.
- `status` is `unavailable` for a row with no kept document. A trajectory past that limit, past the limits of
  `trace_metrics.check_projection_limits`, or that says it covers a part of its run (`_ge_retained_metrics`), still gives
  its tokens and cost. Such a row never replaces an `available`
  one, so a `seat` or `phase` row that a trace filled outlives its files. A `step_seat` row is deleted once its step's
  files and result no longer show the seat.
- The score drain owns the three first-token columns
  ([ADR-0035](../adrs/adr-0035-gateway-ttft-read-time-attribution.md#team-seats)). The drain, a save
  and a purge first lock the rows of the trials they change in the order of the table's key (`lock_actor_rows`).
  The drain does not overwrite first-token columns that a save changed after it read them; that save queues
  another drain. It reads only seats that show the gateway's times or have a timed call, 500 at a time, and
  updates the changed ones of each 500 in one statement.

A row's `source_revision` covers the trial's source and its seats' names and CLIs. A repeated import that adds a
seat or its CLI writes the trial's row, whose trigger queues the preparation (`task_history._project`).
Its `scrub_fingerprint` names the masking rules and secrets, as a transcript's does: a preparation that finds
another one reads the trial again. As with transcripts, a new secret alone queues nothing.
A saved page whose file is gone does not count as a seat, so a seat that an import dropped loses its row.

Historical backfill (`backfill_display_jobs`) also queues a trial with seats or steps whose rows are missing or
from an older source or extractor, even when its display is current, and one that lost its seats and steps but
still has rows, which are then cleared. A trial past the 1,024 limit is queued only while it has rows. It scans bounded UUID-ordered pages across
all unpurged finished or terminal-status trials (all outcomes, lanes, harnesses, and
retry attempts). Only a genuine vault or database outage blocks preparation; missing,
revoked, or expired credentials fall back to live vault keys and shape patterns.
Only admin per-run purge (`purged_at IS NOT NULL`) and owned-run deletion delete derived playback, seat
metrics and pending preparation work (`delete_job_displays`). On Docker, GKE and GCP Batch that same
step discards affected [run group summaries](run-submission.md#stored-run-group-rows-2026-11-06).
Non-purge source updates mark existing `ready` rows
`pending`
without deleting their metadata or chunks while enqueuing replacement preparation (so Zero
and REST stay in sync), and `save_trial_display` preserves an existing saved transcript whose projector and scrub
versions are current when the read returns no replacement content, and with no such copy writes
`unavailable` with `trajectory_absent_or_refused` (an explicit bound writes `display_limit`). The saved transcript and the saved trace metrics come from
the trial's own tree; when that tree holds no agent trajectory (a grader that refused a
regrade before copying the agent's files, STA-170), `with_agent_tree` swaps in the
agent-phase tree (`locate_trial_artifacts(..., phase=AGENT_PHASE)`) if that one holds a
trajectory. It finds trajectories from the trace catalog alone, never listing output
archives. Trace metrics apply the swap inside `_project_metrics`, so a viewer's cold read
gets it as well as the save at finish, and the trial's tree is closed if the agent lookup
fails. Migration `e3b9c7a1d5f2` requeued every regraded trial whose transcript had already
been saved `unavailable` before this fallback existed. Trial records still copy the trial's
own tree, since a swap would drop the grader's own files.

The consumer subscribes to `queue:display-preparation` on the worker's existing
`ge_live_changes` listener before its first queue read. Queue inserts, deletions and
changes to availability, generation, lease or attempts notify at commit, including
writes from source-change SQL triggers. Notifications carry no display content and
do not change read authorization. The durable queue remains the source of work.
Display revision `5dc8b3a74e90` follows worker revision `6b8e2a41c9f0`, which follows
user-runs revision `8494e917aa03` and docs decision revision `b5d3a9f728e1`.
Startup and listener reconnect drain that queue; listener loss parks the consumer
until reconnect without fallback reads. Each database session closes before an idle
wait. One timer tracks the earliest eligible request's stored `available_at`, covering
failed retries and another worker's lease expiry, and queue changes replace that timer.
Claims and deadline calculations use the database clock. The deadline read uses
`FOR UPDATE NOWAIT` so a locked due request raises a database failure instead of
scheduling repeated zero-delay reads. That failure also schedules recovery after an
unchanged unlock, which emits no notification. A failed database operation backs off
exponentially from one second with no ceiling (Code rule 12) while the listener is
available, and a failed request retries `2**attempts` seconds later, at most five
attempts. No reconcile row wakes the consumer (the `display-preparation-asks` row went with
PR 35a, 2026-11-17): the next request's notice ends a long backoff.
Exhausted unleased requests do not schedule a deadline. Shutdown interrupts idle waits
and lets active preparation finish.

On 2026-11-05, three warm 10.2-second idle runs against the empty local
`ge_test_polling_display` queue each made three queue SELECTs before this change:
one initial claim and two five-second polls. Each equivalent run afterward made
two startup SELECTs (claim and earliest deadline), then no timer-triggered queue
reads. Queue rows were unchanged before and after both measurements. The local
PostgreSQL notification tests cover source-trigger writes, rollback, retry and lease
deadlines, generation fencing, row-lock recovery and listener reconnect. Retry and
foreign-lease cases capture a positive database-derived delay, make the fixture row
due without a notification, then release the wait through the production timeout
path; this controlled expiry does not measure native-clock timing. They also
delete the sole future request, observe a wait with no deadline, and verify that the
old deadline produces no additional queue read. Cold-cache and deployed measurements
were not run.

Since 2026-12-01 (STA-115, migration `b7d4e2a9c1f0`), credential and redaction-context
mutations no longer increment `users.display_scrub_generation`, invalidate ready
projections, or withhold transcripts, grading details, logs, or files (`display_scrub.py`
and the five `display_scrub_*` triggers are removed; the existing `display_scrub_generation`,
`scrub_owner_id`, and `scrub_generation` columns stay in place for publication
compatibility). Every prepared REST metadata or chunk read checks only `source_revision`,
`projector_version`, and `scrub_version` (alongside the unchanged authorization checks).
Zero's `trials.display` query filters on `status`, `projectorVersion`, `scrubVersion`, and
`trial_keys`, with no `currentScrubOwner` generation join. Every finished trial and every
retry attempt saves its transcript across all outcomes, lanes, and harnesses until purged.

`trial_display.PROJECTOR_VERSION` is 2 since #2641 (2026-11-23, issue #2155): the fold
now feeds blank lines as paragraph breaks, so a projection stamped 1 is prepared
again on its first read, in every execution lane and harness. `trial_display.SCRUB_VERSION` is 3 since STA-673 (2026-12-10): exact matching also masks a
saved sign-in file's base64 copy, so a projection stamped 2 stays hidden and is prepared
again on its first read, in every scope, harness and lane. It was 2 since PR 1899
(2026-11-15). That version's exact matching masked a
saved key's ASCII-escaped and more deeply nested JSON-encoded forms, so a projection
stamped 1 was hidden and prepared again on its first read. Zero's `trials.display` query names the same version
(`services/zero/src/queries.ts`), held equal by `test_display_projections.py`.
Previously downloaded content remains subject to the browser revocation boundary.

The page shell no longer waits for its transcript. Transcript loading and errors stay
inside the viewer. Viewport loading requests later chunk pages; offscreen transcript
segments unmount while retaining their measured placeholder height. Inactive playback
queries are bounded by count, bytes and time, and keys include user and revision.

## Zero reads

Zero is disabled unless both deployment configuration and the browser endpoint enable
it. No database activation is needed beyond the migrations: access follows the stored permission
list and the key tables (`okf/architectures/zero-display-sync.md`).
Since 2026-11-29 (STA-73) the task document asks no endpoint: `tasks.display` gives a
ready document when the task's stored keys (`task_keys`) hold one of the viewer's, on
every lane ([zero display sync](zero-display-sync.md), Task documents). The trial
document follows the same day: `trials.display` gives a ready document when the trial's
stored keys (`trial_keys`) hold one of the viewer's, on every lane. The run pass writes
those keys, so a trial with no key row yet is read through REST, as are the three reads
that note names under Trial documents.
Canonical and custom benchmark member queries also attach ready shared member-fork facts and
the viewer’s own origin, guarded by both origin and latest task keys (STA-409 A2). Source writes
only enqueue compact change seeds; the behind-fork drain refreshes them after commit. Live keys
refuse revoked origin access even before a stale ready fact refreshes. The canonical Tasks
page reads complete replica facts with no REST counts request; an incomplete or unavailable
page uses one scoped and authorized GET including member counts. The custom page remains
on its own existing counts path.
The browser obtains a dedicated five-minute token through the existing authenticated
API bridge. The token contains identity and expiry, with no provider credential or role.
Browser replica storage is memory-only and closes on identity changes.
Task and trial revocation markers persist until fresh replacement rows arrive; a
stored leaderboard page row that leaves drops the page and sets the same kind of fallback
boundary. A disconnect keeps what Zero was showing until it reconnects and answers
(2026-11-06): a display row, a walked file list and a list's rows stay through the
reconnect's partial re-sync until a complete answer replaces them, and only a complete
empty answer is a revocation. A read waits while a replica will answer (the provider starting it,
Zero's first connect attempt, a connected query not yet complete) instead of reading REST
after a fixed delay (`useZeroWait` in `web/src/lib/zero-connection.ts`, the one rule every
Zero read uses). A token mint still pending after Zero's own 10 s connect deadline fails like a
refused one, so the wait is bounded and REST answers. An invalidated provider
reauthorizes after 30 seconds with a new client, and stale callbacks from the rejected
client cannot invalidate that replacement.
A Zero schema or protocol skew (`SchemaVersionNotSupported`, `VersionNotSupported`, `NewClientGroup`) drops the replica for REST and retries after 30 seconds, then 60, doubling on each further skew (failure-only backoff, since a tab older than the server never connects until reloaded), back to 30 once a client runs a whole 4-minute refresh unskewed, and never past the longest delay a timer takes (about 24.8 days), which would fire at once; the page is never reloaded, which Zero's default `onUpdateNeeded` would do.

The Zero query service scopes each query by the viewer's stored permission keys. A permission-generation event refreshes the token and causes Zero to re-run queries; a tab that misses the event retains its rows until the 300-second token check or expiry (`zero-display-sync.md`).

The Community page uses `useZeroCommunityBenchmarks` for the live published list; its complete empty list is an answer (`zero-display-sync.md`). When its replica disconnects, it reads REST and follows Community events until the new replica snapshot is complete.

Zero replicates a column allowlist for metadata and prepared displays. Since 2026-10-28
`web/src/lib/zero-reads.tsx` also exposes `useZeroBoardParts`, one Analyze board's parts,
and since 2026-10-31 `useZeroCampaign`, `useZeroCampaignTasks` and `useZeroCampaignCards`, a campaign's row, its tiles and the Campaigns tab's cards (the row carrying `firedAt` since 2026-11-01, and `customBenchmarkId` beside a nullable `datasetId` since 2026-11-06). Since 2026-12-13 (STA-905) `useZeroCampaign` stays pending until its detail view delivers its first complete replica answer or the deadline passes—so pre-complete cached list rows lacking `viewers` do not trigger a premature fallback—and the board holds its stored detail read for that wait (`okf/architectures/zero-display-sync.md`). The Analyze panel's issues read REST since 2026-11-30 (STA-76). The board parts and the tiles share one row hook,
`useZeroRows`, which returns undefined until rows arrive complete, then a revocation marker if
they go. Three options, each off unless a reader names it, change that: `emptyIsPending` (board parts: a
replicated board always has parts, so an empty first answer waits for the grant), `keepWhilePending` (a
changed id keeps the id before's rows until its first complete answer, so a re-sorted or paged list does
not blank; given a function, only between the ids it accepts) and `emptyIsAnswer` (a complete empty answer is `[]` and never a revocation, for a list that
can be empty); an empty answer is pending or an answer, so the types refuse both on one read. Since 2026-11-15 `useZeroRunList`, `useZeroActiveRuns` and `useZeroRunsByIds` read the
benchmark Runs tab's stored rows, each with `keepWhilePending` and `emptyIsAnswer`; the list and the in-flight set accept only ids naming the same `submittedBy` (`sameSubmitter`), so Only mine changing shows pending, not the other filter's rows. Since 2026-11-30 (STA-129) `useZeroPersonNames` reads the names and roles of the accounts a page shows the same way (`people.names`, open to every signed-in member rather than filtered to a list; `zero-display-sync.md`, Person names). Its held rows run the deadline too (`heldExpires`). A mounted replica that cannot connect leaves a page it has not shown to REST and keeps the rows it showed. Zero does not
replicate raw credentials or the complete evidence store. Chunk bodies remain behind
the bounded authenticated API. REST remains available when the replica is absent.
A removed replica row hides cached playback and explicitly revalidates metadata. A
404 after known revocation shows an unavailable error and blocks legacy fallback,
including cached legacy evidence, on every workbench and trial transcript path. A 404
with no known revocation is read as an older server (`PreparedDisplayUnsupported`), and,
like any `unavailable` or `failed` display, it enables the legacy raw preview read.

`artifact_absent` is that display's answer for a step scope with no row while the root row
is current or preserved and no preparation request is active; it reports saved rows, not
whether a file exists, so no page skips the raw read on it. The raw preview
`GET /trials/{id}/artifacts/{name}` takes `empty_if_unavailable=true` (default false). For
the combined, explicit root, member or per-step trajectory it answers a bodyless 204 where an
authorized, resolved, unpurged trial's current scrubbed read returns the reader's one
unavailable value (`read_artifact` answers not in the catalog, not on disk and refused by its
safety checks alike, so an unreadable trajectory is a 204 too). An unresolved or denied trial,
a purged run, a thrown error (503 included), and any other artifact keep their status.
Downloads use their own status and may return HTTP 402 under the prepaid download rule.
All of these responses use `private, no-store`. `fetchTracePreview` always sends the flag and
reads a 204 or an older server's 404 as `null`, so the recorded fallback of the workbench and
the trial page, the Traces panel and live-completion recovery behave alike on every lane and harness.
A first Zero task digest matching the REST cache confirms that content without another
workspace request; a first mismatched digest or later revision refreshes the workspace.
On task projection removal the workbench cancels the viewer's outstanding preview and
clears the cached instruction, criteria and run permissions until REST authorizes the task
again. A cached replica row cannot lift that withdrawal. If a complete row returns while
a previously displayed task is being checked or after the check fails, the workbench
requests a fresh preview even for the same content. The first row on a newly opened
page waits for its pending read. A successful matching check needs no duplicate read (STA-1301).
Zero's infrastructure is opt-in per deployment; a code change alone does not provision it or
establish a measured latency improvement.
