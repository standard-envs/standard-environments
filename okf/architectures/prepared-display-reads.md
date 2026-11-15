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
  - "services/api/src/ge_api/services/display_preparation.py"
  - "services/api/src/ge_api/services/worker_wakes.py"
  - "services/api/migrations/versions/20261105_display_queue_wakes.py"
  - "services/api/src/ge_api/services/display_scrub.py"
  - "services/api/src/ge_api/db/tables/display_projections.py"
  - "services/api/src/ge_api/services/sync_reads.py"
  - "web/src/data/prepared-display.ts"
  - "web/src/data/prepared-display-hooks.tsx"
  - "web/src/data/trial-page.ts"
  - "web/src/lib/zero-reads.tsx"
related:
  - "okf/architectures/run-submission.md"
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
depends_on: []
implements: []
supersedes: []
---

# Prepared task and trajectory reads

Task workspace reads reuse verified instruction, configuration and criteria from
Postgres when the task digest, archive digest and projector version match. The API
still evaluates current caller permissions and mutable workspace gates on every read.
A cold workspace read can prepare and store content from the original bundle.

The schema guard permits the prepared task `document` and trial `metadata` JSON
columns; SQL queries relational identity and revision fields rather than JSON fields.
Preparation serializes task content and bounds and scrubs trial metadata. Task reads
validate criteria only; instruction, TOML and trial metadata have no whole-document
read-time validation and come directly from the stored projection.

Completed trajectory playback stores scrubbed metadata separately from ordered ATIF
steps. A normal step fits one chunk; larger steps use ordered fragments, each no more
than 128 KiB of UTF-8. The browser requests eight chunks at a time and renders complete
steps as they arrive. The trial page's own read (`GET /trials/{id}/page`, below) carries
the root trajectory's metadata and its chunk pages from the first until one completes a
step, so the viewer starts with a step to show; later pages load as the viewer scrolls. The root trajectory and each retained step trajectory use the
same contract across harnesses and lanes. Live runs keep their streaming path.
Preparation caps each source and serialized artifact at 64 MiB and each artifact at
4096 chunks, and retains at most 128 MiB of prepared metadata and chunk content per trial.
It checks native source size before folding, checks complete input before scrubbing,
scrubs one complete step at a time, and inserts at most 32 chunks per batch.
Scopes that exceed a preparation limit publish `unavailable` with `display_limit`;
they are never truncated, and retained original files remain downloadable.
An absent step stays pending while the trial's preparation request is active;
only a completed preparation can establish that the step artifact is absent. The
trial page re-reads a pending preparation when its projection row is written (a
`trial:` live event, `okf/architectures/live-events.md`), never on a timer.

The trial page reads what it shows on load through `GET /trials/{id}/page`
(`get_trial_page` in `routers/trials.py`, `web/src/data/trial-page.ts`). Without a `group`
it answers every part in one request. It answers the
trial detail first, so a trial the viewer cannot read is that route's 404 and carries no
parts, then calls each on-load route's own handler in the same session: rewards, gradings,
human review, latest analysis, artifacts, grading details, prepared display metadata and
its first chunk pages, the run's job and the task's `task.toml`. When the trial names a
counted regrade (`grading_retry_trial_id`), the regrade's detail, rewards and grading
details come too, so the verifier shows the regrade's grading without its own reads. If a
regrade part fails (anything but 200, or 404 for an unreadable regrade), the verifier is not
stored and reads its own route, so a temporary failure never shows the original's score. The
task file part runs last and the read commits before it, because that route closes the
session and a close discards a display preparation queued by an earlier part. Each part is that route's
status and JSON body, so a refused part (a reviewer-only read, an absent analysis) keeps
its own status and the panel shows its own refusal. A part that fails for any reason other than
a database error answers 500 for that part alone; a database error fails the whole read. The browser stores each 200 answer,
and each 404 a panel reads as empty, under that panel's own query key, so live events
and later refreshes re-read the individual routes; a refused part, or a
failed page read, leaves the panel to read its route itself. On a page load the browser
sends one request per group in `TRIAL_PAGE_GROUPS`, all at once: `identity` (the detail
alone), `transcript` (display metadata and artifacts), `verifier` (rewards, grading details,
the counted regrade's reads and `task.toml`), `run` (job and analysis) and `evaluation`
(gradings and human review). Each group answers the same 404 for an unreadable trial, and an
unknown group is a 422. The page renders once `identity` lands, so no other part delays the
trial's identity; each other panel waits on its group's request and shows that answer as it
arrives. When a group fails or leaves a panel's answer out, that panel reads its own route,
and the other groups' panels are unaffected. Group reads carry no transcript pages; the
viewer reads them when it opens. The registry is the one list of groups; the web's
`TRIAL_PAGE_GROUPS` names them in the same order (`test_the_web_reads_every_page_group`).
The page read stays fresh for
30 seconds, like finished trial detail. A panel that began reading its own route after the
page read began keeps that newer answer; the one panel read already running when the page
read began is cancelled, or its answer replaced, and the page answer is stored. Reads and
writes the panel makes after that are kept. A running trial's transcript is not stored from the page
read, so the transcript reads its own route and follows the run. A running trial's other
answers (verifier, grade, grading retry, gradings, traces, display metadata and the rest)
are stored already stale: a panel shows them at once and rereads its route when it mounts,
so a trial hovered while running shows its finished verdict when opened. Hovering a trial
link prefetches the read without a group, in place of the detail and display reads, with
`chunks=false`, so a hover carries no transcript pages. Within one request the parts run in
order on one connection, so its time is the sum of its parts' database work. Parts that
read storage (artifacts, grading details and its task manifest, the task file, and the
owner's regrade choices in the trial and regrade detail) release the connection before
each storage wait, so a slow store holds no pooled connection; the next query reconnects.
A close rolls back what is not committed, so the read commits right after the display
reads, which may queue a preparation. The job part asks the live bucket only for a job
with no ingested trial, which a trial's own job never is; the other parts read only the
database.

A durable database queue leases preparation to a serial control-worker consumer.
The display consumer is supervised by the worker: unexpected cancellation or
completion fails the worker, and shutdown observes its outcome before propagating a
failure (the comparison consumer that shared this supervision was removed on 2026-10-28).
Publication, terminal ingestion and source changes enqueue work. Preparation publishes
one complete revision atomically. It releases its database connection before it lists
the trial's artifacts or extracts any step in a projection slot, so no transaction or
lock is held while it waits for a slot (2026-10-28). Queue generations preserve an update that arrives
during a lease; expired leases can be retried. Five failed attempts leave a visible
failure state until re-enqueued. Historical backfill scans bounded UUID-ordered pages.
A failed scrub-material lookup withholds content. Purge deletes derived playback as
well as pending preparation work.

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
unchanged unlock, which emits no notification. Failed database operations back off
exponentially from one to thirty seconds while the listener is available; exhausted
unleased requests do not schedule a deadline. Shutdown interrupts idle waits and lets
active preparation finish.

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

Credential mutations increment one indexed user scrub generation, without deleting
or enqueuing that user's historical trials. Every prepared REST metadata or chunk
read compares the projection's captured job owner and generation to the current
owner row under a shared lock. Stale content stays hidden and the first requested
trial durably enqueues its own preparation; repeated reads coalesce that request.
Preparation checks the generation before cache reuse and publication, and failures
stamp the current generation so their retry state remains visible. A generation
change detected during active preparation requeues only that trial; expired final
leases retain their visible failure and explicit Retry contract. Job-specific
scrub-context changes still invalidate that job's scopes and queue generation.
This rule applies to all retained trajectory scopes, harnesses and execution lanes.
The optional replica joins each captured owner generation to the same current user
generation, so a replicated credential mutation removes stale metadata rows.
Previously downloaded content remains subject to the browser revocation boundary.

The page shell no longer waits for its transcript. Transcript loading and errors stay
inside the viewer. Viewport loading requests later chunk pages; offscreen transcript
segments unmount while retaining their measured placeholder height. Inactive playback
queries are bounded by count, bytes and time, and keys include user and revision.

## Zero reads

Zero is disabled unless both deployment configuration and the browser endpoint enable
it. No database activation is needed: the permission endpoint writes nothing and no
authorization trigger exists.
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

Named Zero queries request at most 100 selected resource IDs. The API re-resolves the
current account and applies the existing task, trial, job and run-group read policies.
This includes benchmark grants, retry lineage, private drafts, generated tasks and
owner-only evidence. The API answers which of the asked ids the viewer may read and
stores nothing: no grant, no epoch, no lock a writer waits on. Every replicated query
is filtered to the answered list, and Zero asks again at its retransform interval
(5 s), so a revocation lands within that interval plus replication lag.

Zero replicates a column allowlist for metadata and prepared displays. Since 2026-10-28
`web/src/lib/zero-reads.tsx` also exposes `useZeroBoardParts`, one Analyze board's parts,
since 2026-10-31 `useZeroCampaign`, `useZeroCampaignTasks` and `useZeroCampaignCards`, a campaign's row, its tiles and the Campaigns tab's cards (the row carrying `firedAt` since 2026-11-01, and `customBenchmarkId` beside a nullable `datasetId` since 2026-11-06),
and since 2026-11-01 `useZeroImprovementIssues`, the state of the issues on the Analyze panel
(`okf/architectures/zero-display-sync.md`). The board parts and the tiles share one row hook,
`useZeroRows`, which returns undefined until rows arrive complete, then a revocation marker if
they go. Zero does not
replicate raw credentials or the complete evidence store. Chunk bodies remain behind
the bounded authenticated API. REST remains available when the replica is absent.
A removed replica row hides cached playback and explicitly revalidates metadata. A
404 after known revocation shows an unavailable error and blocks legacy fallback,
including cached legacy evidence, on every workbench and trial transcript path.
A first Zero task digest matching the REST cache confirms that content without another
workspace request; a first mismatched digest or later revision refreshes the workspace.
Task projection removal likewise hides cached instruction and criteria until a fresh
authorized workspace read succeeds; revocation markers survive replica disconnection.
Zero's infrastructure is opt-in per deployment; a code change alone does not provision it or
establish a measured latency improvement.
