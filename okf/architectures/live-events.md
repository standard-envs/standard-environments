---
type: architecture
title: "Browser Live Events"
description: "How an open page waits for the row change it needs: table triggers notify subjects on commit, the API streams subject names over SSE, and the page re-reads through REST; no page re-reads on a timer."
resource: "web/src/lib/live-events.tsx"
tags:
  - architecture
  - web
  - api
  - database
timestamp: "2026-11-03T12:00:00Z"
status: draft
sources:
  - resource: "services/api/migrations/versions/20261103_live_changes_notify.py"
  - resource: "services/api/src/ge_api/services/live_changes.py"
  - resource: "services/api/src/ge_api/routers/live.py"
  - resource: "web/src/lib/live-events.tsx"
covers:
  - "services/api/migrations/versions/20261103_live_changes_notify.py"
  - "services/api/migrations/versions/20261103_studio_load_progress.py"
  - "services/api/src/ge_api/services/live_changes.py"
  - "services/api/src/ge_api/routers/live.py"
  - "services/api/src/ge_api/services/task_share_invalidation.py"
  - "services/api/src/ge_api/services/worker_wakes.py"
  - "services/api/migrations/versions/20261105_worker_user_wakes.py"
  - "services/api/migrations/versions/20261105_cli_listing_queue_wakes.py"
  - "services/api/src/ge_api/services/studio_control.py"
  - "web/src/lib/live-events.tsx"
  - "web/src/lib/live-events.test-support.tsx"
  - "web/eslint.config.mjs"
related:
  - "okf/architectures/zero-display-sync.md"
  - "okf/runbooks/agent-and-review.md"
---

# Browser Live Events

CLAUDE.md Code rule 10 forbids polling in every layer. A page that waits for something
(a job to start, scores to be stored, a model list to land) waits for an event instead of
re-reading on a timer. The event path reuses what already runs: Postgres NOTIFY, the API's
one LISTEN connection per replica, and the SSE response shape of the Task QA stream.

## Rules this sets for users

- An open page re-reads as soon as the change it waits on commits. After a frame, a stream
  holds its next one for `BATCH_SECONDS` (1 s), so a burst of writes costs one re-read a
  second. No page re-reads on a timer. The one change no write announces, a zone
  stockout aging out, is re-read once at the moment the group read says it lapses.
- If a tab's live stream drops, the page re-reads once when it reconnects, then waits again.
  A re-read that fails (a network error or a 5xx answer) is tried again at the stream's next
  heartbeat, every 15 s, until it succeeds; an API refusal (4xx) is not asked again.
  A hidden tab holds no stream; showing it reopens the stream and re-reads once.
- A stream carries only subject names ("this changed"), never data. Access is checked once,
  when the tab subscribes, with the read rules Zero and REST use (`sync_reads`). A subject
  the viewer may not read is dropped from the stream without an error, so that page simply
  hears nothing for it; every re-read still goes through REST, so a viewer who loses access
  gets the REST refusal on the next read. A per-user subject is only ever the viewer's own.
- The run launcher reads lane readiness when it opens, on window focus, and on submit, and
  the API still refuses a launch on a lane that is not ready.
- The endpoint list re-reads when an endpoint's stored status or probe changes and on window
  focus. A relay whose heartbeats stop without a CloseProxy shows as disconnected on the next
  focus or change, because heartbeats update `last_seen_at`, which no trigger watches.
- Job logs re-read when the job's status or stage changes, plus a Refresh logs button,
  until the job-log live tail lands.

## Database: triggers name subjects

Migration `20261103_live_changes_notify` holds one registry, `LIVE_TABLES`: per table, the
subjects a change names (a SQL query over the written row `r`) and the columns a page waits
on. Each row becomes a function `live_change_<table>()` and two triggers: one on insert and
delete, one on update guarded by `WHEN (OLD.cols IS DISTINCT FROM NEW.cols)`, so a heartbeat
or counter column that no page waits on sends nothing. The function calls
`pg_notify('ge_live_changes', '<kind>:<id>')` once per subject. Postgres sends a
notification only at commit, folds repeats within one transaction, and takes no row lock, so
every writer (worker, API, Temporal activities) is covered without being edited. The next
table is one more registry row. A purge or owned-run delete stamps `job_submissions.purged_at`,
which is watched, so open run lists drop the row at its commit. An owner's sampling or quantization
edit (`sampling_*`, `quantization`, `declared_quantization` on `endpoint_models`) is watched
too, so another tab's endpoint list re-reads it. A job's group is found through `run_group_jobs`
or, for a retried slot, through `run_group_attempt_executions` (the replacement job has no
`run_group_jobs` row), so a retry's job, trial and grade writes wake its group too. A
cancel, pause, resume or reopen writes a watched `run_groups` column (`cancel_requested_at`,
`paused_at`, `reopened_at`), and so does a task-version delete that shrinks a group
(`selected_task_count`, `planned_trial_count`), so the group's list row, detail, lineage and
retry state re-read on it; a paused group writes nothing while held, so nothing re-reads it. A
placement decision wakes its group, and a zone stockout wakes each group whose decision is in
that zone's region for that machine shape. A stockout ages out with no write, so the run
group read carries `stockout.expires_in_seconds` (the oldest mark's remaining life on the
database clock) and `useRunGroups` and `useRunGroup` re-read once when it is up. `dataset_pipeline_runs.publication_dataset_id` is
watched, so the imports page shows Open benchmark as soon as a publish stores it. A
repository source's delete cascades to its imports after the source row is gone, so
`repo_sources` notifies its owner's `repo_imports:` itself; a registry row with no watched
columns gets only the insert-and-delete trigger. One trigger pair lives outside `LIVE_TABLES`:
migration `cbcb6d8445ff` sends `community` from `custom_benchmarks` only for a row that is or was public
(an update `WHEN` that tests both `OLD` and `NEW`), which a registry row cannot express.

| Kind | Key | Who may hear it |
|---|---|---|
| `job`, `trial`, `run_group` | row id | the `sync_reads` read rule of the same name |
| `analysis` | row id | the REST read (`analysis_facts`) in any status, from `REST_READS`: Zero's rule serves only ready, indexed analyses, and a page waits on a queued one |
| `user` | user id | that user: their jobs, run groups and analyses |
| `endpoints`, `listings`, `repo_imports`, `skill2env` | user id | that user, kept apart from `user` so a busy run wakes none of these pages |
| `scores` | none | any signed-in viewer: the score drain finishing |
| `pipelines` | none | any signed-in viewer: the pipelines page lists every run |
| `community` | none | any signed-in viewer: a published custom benchmark changed or was unpublished |

## API: one stream per tab

`main.py` adds `ge_live_changes` to the existing `TaskShareAuthorizationListener`, and the
listener calls `live_wakes.resync` after a reconnect (notices may have been lost while it was
down). `GET /live/stream?s=<subject>...` (`routers/live.py`, OpenAPI operation id
`streamChanges`, since Task QA's stream is `stream`) checks the asked subjects once
through `readable_subjects` and the `LIVE_KINDS` registry, sends `event: ready` with the
subjects it kept, then one `data:` frame per batch of changed subjects. After a frame it holds
`BATCH_SECONDS` before the next, as Task QA does, so a burst of writes is one re-read. A
`resync` frame tells the tab to re-read everything. `LiveWakes` keeps streams by subject and
runs one heartbeat timer per process while any stream is open. A quiet stream sends it as an
`event: heartbeat` frame, which keeps the tunnel from closing an idle stream and is when the
tab retries any subscription whose last read failed.

## Worker cancellation

Each worker process that serves job activities adds `ge_live_changes` to its own
`TaskShareAuthorizationListener`. `WorkerWakes` routes subjects without the SSE
heartbeat. Image composition subscribes to the job and its owner's subjects before
reading cancellation and `User.is_active`, then closes the read session before waiting.
A `job_submissions.cancel_requested_at` commit sends `job:<id>`; migration
`20261105_worker_user_wakes` sends `user:<id>` when `users.is_active` changes.

Each Docker subprocess races completion, that cancellation wait and its deadline.
Cancellation stops the process group during base checks, builds and certification.
Before composition, a listener availability check defers an unstarted build without
charging its launch attempt. Listener loss or worker shutdown during a Docker wait
stops and reaps the subprocess, then uses the charged attempt's normal retry budget.
An exhausted attempt fails both the job and its build spec; the original start time
is retained. Reconnection subscribes every channel before enabling retries to read
fresh state, including changes committed while the listener was disconnected.
There is no idle state timer or new reconcile in this path. Other worker waits remain
for later work; Zero's authorization timers remain unchanged.

The same worker listener also subscribes to private `ge_worker_queues` notices.
The CLI listing consumer registers `queue:cli-model-listing` before reading its
durable JSON requests and drains again after reconnect. Its SQL trigger notifies
inserts, deletions and changes to `requested`, including lease claims and results.
The browser listener does not subscribe to this channel. Only an enabled control
worker runs listings; its original writer still checks the credential and secret
before saving. Empty queues wait for a notice, reconnect or shutdown; pending
leases retain their actual expiry deadline, and failed database operations back off.
The deadline session closes before waiting. Its `FOR UPDATE NOWAIT` turns a locked
ready request into bounded failure recovery. A plain read would repeatedly schedule
zero delay; skipping the row would wait indefinitely after an unchanged unlock,
which emits no notice.

## Browser: one EventSource, many queries

`LiveEventsProvider` (in the `(app)` layout) opens one `EventSource` per tab while any
subscription exists. `useLiveSubjects(subjects, queryKey)` registers a query's subjects and
invalidates that key when one changes; falsy subjects subscribe to nothing, which is how a
query waits only while it is queued or running. Subscriptions added in one tick reopen the
stream once, and the old stream stays open until the new one sends `ready`, so no change
falls between them. `readUntil` and `waitForQuery` serve the two imperative waits (a first
pick, a relist) the same way, each with its own deadline and no timer re-read. They and the Studio
load form's progress follow run one read at a time (`oneAtATime`): a change that lands
mid-read asks for one more read after it, so an older reply never lands after a newer one.

A dropped connection is retried by `EventSource` itself. A stream the API refuses (an HTTP
error status) is reopened after 2 s, doubling to at most 30 s with up to 25% jitter, and
the delay starts over once a stream sends `ready`. While `document.visibilityState` is
`hidden` the provider closes the stream and keeps its subscriptions.

A page reads a row and then subscribes, so a change can land in between. Two rules close
that gap. When a stream sends `ready`, every subscription whose subject that stream newly
hears re-reads once; "hears" means the subjects the `ready` frame lists as kept, so one the
server refused on an earlier stream and accepts now re-reads too. When a subscription joins a stream that already hears its subject, it
re-reads only if a frame for that subject arrived after its query's read began.

`web/eslint.config.mjs` refuses a `refetchInterval` that is not `false`, any `setInterval`, a
sleep inside a loop, and a refetch inside a loop, outside tests. Three lines carry a reasoned
disable: the API keys page's clock, the grade panel's score animation, and the repo import
page's one-click retry of failed sets.

## Studio load progress

Unsloth Studio has no progress push (`GET /v1/load-progress` is a snapshot; recorded
OpenAPI probe, 2026-10-04). A process that runs loads runs one follower across all of them
(`_follow_loads` in `studio_control.py`): every 2 s it reads each running load's snapshot and
stores it when it changed, one `model_endpoints` column per Studio field
(`studio_load_phase`, `studio_load_bytes_loaded`, `studio_load_bytes_total`,
`studio_load_fraction`). The phase is Studio's own text, so `load_progress` in
`ge_core.adapters.studio_control` scrubs the endpoint's key out of it before anything stores
or shows it, as Studio errors are. The `model_endpoints` trigger turns that write into an `endpoints:`
event, the load form re-reads the progress route on it, and the route serves the stored row
instead of asking Studio. The load task clears the columns with its lease. Load state and
errors still live in the process-local job registry, as before. A failed write is retried on
the next tick, and so is the load's final clear of its lease and progress, which is how the
page hears the load end. A failed Studio read keeps the stored progress rather than storing zeros.
Each tick follows every load at once, so one slow or unreachable Studio holds back no other
load's write.

A load whose job died with its process (a deploy or crash mid-load) is adopted by the next
progress read that finds Studio loading with no job for that endpoint: the read stores the
progress, registers a job for the follower, and the follower ends that job when Studio goes
idle or once it has followed it for the lease a load started here gets, clearing the columns
so the page hears the end. During a release the old and new API share the port, so another
process may end the load and clear the row first; the follower's lease-guarded clear then
changes nothing, and it sends the owner's `endpoints:` subject itself so the page reads again.
The load form retries a failed
progress read after 1, 2 and 4 s before it gives up; that retries a failed request and never
re-reads an unchanged load.

## Out of scope

Server-side timers stay as they are and are listed in the PR: Zero's publication check and
retransform, the Zero VM release read, Deploy's report reads, the bucket trial stream's
fixed re-ask in `routers/trials.py`, and `_wait_for_endpoint` in `studio_control.py`, which
re-reads trial use every 2 s before applying Studio settings.
