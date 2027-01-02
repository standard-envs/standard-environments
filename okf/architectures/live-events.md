---
type: architecture
title: "Browser Live Events"
description: "Browser queries follow committed row changes through Postgres NOTIFY and SSE; legacy polling across services, infrastructure and development tooling remains pending conversion."
resource: "web/src/lib/live-events.tsx"
tags:
  - architecture
  - web
  - api
  - database
timestamp: "2026-12-22"
status: draft
sources:
  - resource: "scripts/polling_guard/bindings.py"
  - resource: "scripts/polling_guard/python.py"
  - resource: "services/api/migrations/versions/20261103_live_changes_notify.py"
  - resource: "services/api/migrations/versions/20261217_comparison_verdict_live_changes.py"
  - resource: "services/api/migrations/versions/20261106_studio_in_use_wakes.py"
  - resource: "services/api/migrations/versions/20261127_live_lane_readiness.py"
  - resource: "services/api/migrations/versions/20261202_credential_display_health.py"
  - resource: "services/api/migrations/versions/20261211_gateway_call_records_live.py"
  - resource: "services/api/migrations/versions/20261212_gateway_call_ttft.py"
  - resource: "services/api/src/ge_api/services/live_changes.py"
  - resource: "services/api/src/ge_api/routers/live.py"
  - resource: "packages/ge-core/src/ge_core/ports/identity.py"
  - resource: "packages/ge-core/src/ge_core/adapters/api_key_identity.py"
  - resource: "web/src/lib/live-events.tsx"
  - resource: "web/src/components/refinements.tsx"
  - resource: "web/src/components/measured-verdicts.tsx"
  - resource: "web/src/data/comparison-verdicts.ts"
  - resource: "web/src/lib/query-client.ts"
  - resource: "web/src/lib/api-transport.ts"
  - resource: "services/worker/src/ge_worker/service.py"
  - resource: "services/worker/src/ge_worker/schedules.py"
  - resource: "services/worker/src/ge_worker/workflows/dispatcher.py"
  - resource: "services/api/src/ge_api/services/task_qa.py"
  - resource: "services/api/src/ge_api/main.py"
  - resource: "packages/ge-core/src/ge_core/plugin_session.py"
  - resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - resource: "packages/ge-core/src/ge_core/harbor_process.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/harbor/supervisor.py"
  - resource: "services/zero/src/launcher.ts"
  - resource: "web/src/lib/zero-reads.tsx"
  - resource: "infra/temporal/config.yaml"
  - resource: "scripts/web_dev.py"
  - resource: "scripts/polling_guard/common.py"
  - resource: "scripts/polling_guard/javascript.py"
  - resource: "scripts/polling_guard/javascript_recognition.py"
  - resource: "scripts/polling_guard/parser/src/worker.mjs"
covers:
  - "services/api/migrations/versions/20261229_trial_team_member_triggers.py"
  - "scripts/polling_guard/bindings.py"
  - "scripts/polling_guard/python.py"
  - "services/api/migrations/versions/20261103_live_changes_notify.py"
  - "services/api/migrations/versions/20261217_comparison_verdict_live_changes.py"
  - "services/api/migrations/versions/20261106_studio_in_use_wakes.py"
  - "services/api/migrations/versions/20261114_live_run_group_retry.py"
  - "services/api/migrations/versions/20261127_live_lane_readiness.py"
  - "web/src/data/run-groups-hooks.ts"
  - "web/src/data/analyze-run-ownership.ts"
  - "services/api/migrations/versions/20261115_retry_state_missed_wakes.py"
  - "services/api/tests/test_studio_in_use_events.py"
  - "services/api/migrations/versions/20261105_live_activity_notify.py"
  - "services/api/migrations/versions/20261103_studio_load_progress.py"
  - "services/api/migrations/versions/20261107_drop_studio_progress.py"
  - "services/api/src/ge_api/services/live_changes.py"
  - "services/api/src/ge_api/services/benchmark_sharing.py"
  - "services/api/src/ge_api/services/dataset_groups.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "services/api/src/ge_api/routers/live.py"
  - "services/api/tests/test_live_changes.py"
  - "services/api/tests/test_benchmark_analysis_owners.py"
  - "services/api/tests/test_live_drain.py"
  - "packages/ge-core/src/ge_core/ports/identity.py"
  - "packages/ge-core/src/ge_core/adapters/api_key_identity.py"
  - "services/api/src/ge_api/services/task_share_invalidation.py"
  - "services/api/src/ge_api/services/trial_stream.py"
  - "services/worker/src/ge_worker/batch_events.py"
  - "infra/gcpbatch/relay_events.tf"
  - "services/api/tests/test_trial_stream_invalidation.py"
  - "services/api/src/ge_api/services/worker_wakes.py"
  - "services/api/migrations/versions/20261105_worker_user_wakes.py"
  - "services/api/migrations/versions/20261105_cli_listing_queue_wakes.py"
  - "services/api/src/ge_api/services/studio_control.py"
  - "web/src/lib/live-events.tsx"
  - "web/src/components/refinements.test.tsx"
  - "web/src/components/measured-verdicts.tsx"
  - "web/src/data/comparison-verdicts.ts"
  - "web/src/lib/api-transport.ts"
  - "web/src/lib/api-transport.test.ts"
  - "web/src/components/measured-verdicts.test.tsx"
  - "web/src/lib/live-events.test-support.tsx"
  - "web/src/lib/live-events-drain.test.tsx"
  - "web/eslint.config.mjs"
  - "services/api/src/ge_api/routers/trials.py"
  - "services/zero/src/launcher.ts"
  - "services/worker/src/ge_worker/schedules.py"
  - "services/worker/src/ge_worker/workflows/dispatcher.py"
  - "infra/main-vm/compose.yaml"
  - "services/api/src/ge_api/services/identity_lifecycle.py"
  - "services/api/src/ge_api/services/identity.py"
  - "infra/main-vm/ge-release.sh"
  - "infra/main-vm/set-release.sh"
  - "infra/zero/ge-zero-release.sh"
  - "infra/zero/set-zero-release.sh"
  - "infra/control-plane/dev/release_events.tf"
  - "scripts/release_report_wait.py"
  - ".github/workflows/deploy.yml"
  - "scripts/dispatch_sandbox_bake.py"
  - "scripts/sandbox_bake_state.py"
  - ".github/workflows/release-healer.yml"
  - "infra/beast/arm-release-healer.sh"
  - "scripts/release_healer.py"
  - "infra/beast/ge-release-healer.service"
  - "services/api/src/ge_api/services/task_qa_wakes.py"
  - "services/api/src/ge_api/routers/task_qa_sessions.py"
  - "infra/systemd/user/ge-cli-run-followup.service"
  - "scripts/cli-run-followup.sh"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/services/dataset_pipelines.py"
  - "services/orchestrator/src/ge_orchestrator/runner_build_executor.py"
  - "packages/ge-core/src/ge_core/filesystem_events.py"
  - "services/orchestrator/tests/test_runner_build_executor.py"
  - "services/orchestrator/tests/test_runner_build_executor_events.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner_waiters.py"
  - "scripts/bake_batch_boot_image.py"
  - "infra/gcpbatch/bake_events.tf"
  - "scripts/watch_pr.py"
  - "scripts/watch_pr_hook.py"
  - ".codex/hooks.json"
  - "services/api/src/ge_api/services/image_compose.py"
  - "services/api/src/ge_api/services/display_preparation.py"
  - "services/api/src/ge_api/services/bundle_stream.py"
  - "services/api/src/ge_api/routers/task_qa.py"
  - "services/api/src/ge_api/services/task_qa.py"
  - "services/api/src/ge_api/main.py"
  - "cli/src/ge_cli/_gateway_smoke.py"
  - "packages/ge-core/src/ge_core/plugin_session.py"
  - "packages/ge-core/src/ge_core/live/vm.py"
  - "packages/ge-core/src/ge_core/agy_conversation.py"
  - "packages/ge-core/src/ge_core/agy_mcp_bridge.py"
  - "packages/ge-core/src/ge_core/harbor_process.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/supervisor.py"
  - "packages/ge-core/src/ge_core/harbor/source_network.py"
  - "packages/ge-core/src/ge_core/benchmark_agents/apex_terminal.py"
  - "packages/ge-core/src/ge_core/benchmark_agents/mcp_stdio.py"
  - "packages/ge-core/src/ge_core/runner_bootstrap.py"
  - "services/worker/src/ge_worker/activities.py"
  - "services/worker/src/ge_worker/local_supervisors.py"
  - "services/worker/src/ge_worker/workflows/job_workflow.py"
  - "services/worker/src/ge_worker/workflows/task_qa.py"
  - "services/worker/src/ge_worker/workflows/plugin_run.py"
  - "services/worker/src/ge_worker/workflows/preparation_awaiter.py"
  - "web/src/lib/zero-reads.tsx"
  - "infra/temporal/config.yaml"
  - "infra/temporal/provision.sh"
  - "infra/main-vm/env.example"
  - "scripts/prod_logs.py"
  - "scripts/web_dev.py"
  - "scripts/polling_guard/common.py"
  - "scripts/polling_guard/javascript.py"
  - "scripts/polling_guard/javascript_recognition.py"
  - "scripts/polling_guard/parser/src/worker.mjs"
  - "scripts/polling_guard/parser/setup.sh"
  - "scripts/polling_guard/parser/package.json"
  - "scripts/polling_guard/parser/pnpm-lock.yaml"
  - "scripts/polling_guard/parser/pnpm-workspace.yaml"
  - "scripts/probe_cli_self_update.py"
  - "mise.toml"
  - "services/api/tests/test_harbor_dataset_import.py"
  - "services/api/tests/test_task_qa_wakes.py"
  - "services/worker/tests/test_plugin_run_workflow.py"
  - "services/worker/tests/test_harbor_preactivation_boundary.py"
  - "packages/ge-core/tests/test_local_runner.py"
  - "packages/ge-core/tests/test_harbor_shim_boundary.py"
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

- Settings > Activity, owner only, re-reads its counts when work starts, ends or launches. A
  non-owner who asks for the `activity` subject hears nothing.

- A task page's Runs list is read again as a run of the task's family finishes or is regraded,
  whoever launched it. No stream subject names a task, so it watches the family's Zero rows
  (`runs.byFamily`, `useLiveTaskRuns` in `web/src/data/runs-hooks.ts`), which the reader's keys
  already scope. Trial rows are written as a run ends, so a run in flight re-reads nothing.
  Where no replica answers, the list hears only `user_runs:<viewer>`, the viewer's own runs and
  regrades; another person's shows on reload. It takes no `trial:` subject per listed row,
  which on a task with many runs would pass the stream request's size bound. `user_runs:` is also
  sent as stored run rows and group summaries are written, so one run can re-read the list there
  several times. Harbor checks and validity-gate runs have no row in the family feed. A check of the
  shown version re-reads the list anyway: the header's card, on `harbor_checks:<task>`, re-reads the
  task's keys once it reads a new recording, and the list's key sits under the task's. A gate run,
  and a check on another version, wait for a reload.

- An open page re-reads as soon as the change it waits on commits. After a frame, a stream
  holds its next one for `BATCH_SECONDS` (1 s), so a burst of writes costs one re-read a
  second. These browser queries do not poll; backend reads listed below remain. The one change no write announces, a zone
  stockout aging out, is re-read once at the moment the group read says it lapses.
- If a tab's live stream drops, the page re-reads once when it reconnects, then waits again.
  A failed re-read is tried again at the stream's next heartbeat, every 15 s, until it
  succeeds; the tab asks each failed query alone, by its exact key. A retry refetches without
  invalidating, so asking again neither purges benchmark query results nor
  messages the account's other tabs (`reread` in `live-events.tsx`); a 401, 403 or 404 answer
  still purges them and tells other tabs, as for any benchmark read. An API refusal is not
  retried: an error whose `status` is 400 to 499, other than 408 and 429, whichever web client
  threw it (`refused` in `web/src/lib/live-events.tsx`). The rule reads that status, so every
  web read a page queries puts the response's status on the error it throws for a failed
  response; `web/src/data/live-refused-reads.test.tsx` checks that each read it lists puts the
  refusal status on its error and is not asked again on a heartbeat. On every page, a 403 on any read also drops the rows that query had
  cached, and the read is not retried (`createQueryClient` in `web/src/lib/query-client.ts`).
  A 404 on a read of a run, its trials or its group drops its rows too (`RUN_ROOTS`, 2026-12-08),
  because that is how the API refuses one. Those reads are not retried after a 404; a 404 on
  another query still gets the usual single retry.
  A viewer who lost access (a run or benchmark made private, removal from an org, a revoked
  key) then sees the page's failure view instead of those rows. Copies a page keeps outside the
  cache are dropped on the same 403 (`refusedAccess`): `usePersonNames` drops the names it kept
  from earlier answers. Settings reads saved plugin sources from the admin-only Zero
  snapshot, with one REST read when sync is disabled or unavailable. Zero withdrawal
  or a 403 from a source request closes the editor, drops rows and suggestions, and
  aborts outstanding requests.
  A 401, a 5xx or a network
  failure keeps the rows, because a refreshed token or the next read brings them back. When
  a benchmark refusal clears results after a 401, 403 or 404, it gives a query with no error
  of its own a stand-in marked `purged`. A later refusal replaces that stand-in with a new
  one, so its reader sees that the read was cleared again (2026-12-07, STA-417), and leaves a
  query's own server error in place. The stand-in is not a refusal, so
  that query is asked again. A custom benchmark's page keeps the header Zero serves through
  the 401 stand-in, which a 401 or 403 on any benchmark leaves on all of them; the 404 one,
  left only on the benchmark that answered 404, still hides it (2026-12-07, STA-417). Only a
  query a page has mounted is retried: an error left under a key the viewer paged away from
  is skipped, so it cannot keep the page's other reads repeating.
  A hidden tab keeps its stream and its Zero replica. Changes that arrive while it is hidden
  wait. Showing the tab re-reads the subscriptions whose subjects changed, once, and retries
  the other failed queries.
- A stream carries only subject names ("this changed"), never data. Resource access is
  checked when the tab subscribes, with the read rules Zero and REST use (`sync_reads`).
  `benchmark_groups` and `refinement` (kind `guarded`) are checked again before each
  delivery. Until the check answers, the change waits, a benchmark's with the viewer's own
  notice for the same benchmark, and the tab's other changes go out
  ([ADR-0081](../adrs/adr-0081-benchmark-group-notice-readers.md)). So someone whose share
  of a workflow ended stops hearing that its refinement changed, with the page still open.
  Operator subjects also revalidate before ready, changed batches and reconnect resyncs;
  demotion removes them from the open stream. An operator-bearing stream whose identity
  becomes inactive, deleted or tombstoned loses all subscriptions. The re-check
  (`authenticate_for_stream`) only looks up the account the token's identity already maps
  to (`principal_for_identity`) and never takes first sign-in's create branch, so a
  deleted identity is refused with no user, identity or contributor row written. It never
  writes the token's email or claims a profile lookup either, and it reads the identity and
  account in one transaction, one connection checkout per re-check. Revocation discards
  private notices silently, leaving the existing
  heartbeat cadence intact so a frame or connection closure cannot reveal private write
  timing. Every content re-read still goes through REST. A per-user subject is only the viewer's own.
- Lane pickers read readiness on open and on a `lane_readiness` notice. They re-read once
  when the stream first confirms the subject to cover any change since the picker opened.
  Window focus alone starts no read. The benchmark launcher, task and draft workbenches,
  and grading retry have a Recheck readiness button. The benchmark launcher re-reads on submit.
  The saved workbench reads lane labels on open. On its run view, only an eligible grading
  retry picker subscribes to readiness. The draft workbench pauses readiness notices
  while a pending or running job hides its picker. A readiness refusal ends heartbeat
  retries. A retryable read failure still recovers on the next heartbeat.
- GCP Batch reads the selected policy's last stored runner image check. The API probes the
  Docker daemon on a Local Docker readiness read and at task launch. Batch
  and Docker team support comes from the [release's wheels](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)
  at each readiness read. A hosted team uses the same job and transcript
  notices as an ordinary run. Choose Recheck readiness
  after a Docker daemon change. If an explicitly chosen grading lane becomes unavailable,
  both grading actions wait for a ready or preparable lane selection.
- The dataset leaderboard (`useDatasetLeaderboard`: its completed and progress sections; and
  `useDatasetLeaderboardSnapshot` for `BenchmarkAnalyze` SE Analyze, while `analyze-candidates` keeps its run-group wake)
  reads signed-in Zero first (`datasets.rounds` and `canonicalBenchmarks.membersByOrdinals`) and,
  during REST fallback (signed-out, derived corpus, non-UUID or disconnected client, withdrawal,
  unpublished header, or missing or incomplete members),
  re-reads on `leaderboard:<dataset id>` and, while either unmasked REST section says scores are updating,
  on `scores`, which re-reads both because a drain can add a completed round. The two
  sections share one subscription on the `leaderboard` key prefix, so one event re-reads
  both once; a subscription per section would purge and message the account's other tabs
  twice. Each read records a start order, so a progress response that started before the
  completed response cannot make a stale Building state win. Status comes from the header's
  `scores_updating` and `scores_stale` flags; a withdrawal or a disconnect after Zero answered
  clears every cached snapshot and offset under `["datasets", viewer, datasetId, "leaderboard"]`,
  aborts in-flight REST reads and masks until a fresh REST answer, and shows Building while the
  board is unpublished, then live rows resume on republish. `useDatasetLeaderboardSnapshot` filters
  the live `datasets.rounds` header to its completed rows (the subscription still carries the
  board's incomplete rows) and opens no member, name or progress read; the live Standard and Analyze
  boards omit the client limit and offset, listing every completed round while REST's snapshot
  still returns at most 1,000 and reports the real total. They no
  longer re-read on window focus (2026-11-27). Only the progress section's first load keeps
  the client default of two tries (`firstLoadRetries` in `web/src/data/hooks.ts`). Every read
  after its first success or final failure tries once, so a failing refresh does not delay the
  completed section's next re-read with a second attempt. When a refresh over held figures
  fails, the page keeps them and shows "Could not refresh round progress" with a "Retry
  progress" button until a progress read succeeds. On a 401, 403 or 404 the benchmark session
  clears the held figures instead. The page ranks the community pool only, so a
  viewer's own private run is never in it. Four
  things the page reads on each request mark no header, so their writers send
  `leaderboard:<dataset id>` themselves (`notify_leaderboard_pages` in
  `services/live_changes.py`). The four are a contributor's display name (a profile save,
  or a WorkOS profile that fills a missing name), the completed section's analysis link (a
  ready report uploaded, filed or deleted on a round, even where a newer analysis stays
  the one linked), an observed reasoning effort (job ingest, receipt replay, the backfill
  command and the worker-start re-key) and a round id the registry inserts. A transaction
  sends each dataset's subject once, and a repeat that changes nothing sends none. The
  name and effort writers find their datasets by contributor or configuration digest, in one
  statement per write call (the backfill command: one per row that adds a level). A dataset
  with a built header is matched in its stored round rows. No index leads with either column
  filtered there. On 2026-11-27 in production, the contributor lookup for a user id that
  matches nobody scanned the 550 stored round rows. It took 19.8 ms on a cold first run and
  1.6 ms on each of two warm runs. The same day, the configuration lookup for a digest that
  matches nothing was an index-only scan of the primary key, at 8.0 ms cold and 0.17 ms and
  0.22 ms warm. A built dataset whose stored rows do not yet hold that account or
  configuration gets no wake from the write. A dataset with no built header has no row to
  match, so the same statement reads the trials its live page counts (`unbuilt_boards_showing`
  in `services/dataset_leaderboard.py`): eligible, public, unpurged Harbor trials of a version
  of a member task, up to the pinned one. It skips the page's regrade-root check and its
  paging, so it can wake a page whose matching round is not on screen. On 2026-11-27 in
  production, 465 of 527 published datasets had no built header, and 264 of those had a trial
  on a member task. The backfill commits one row at a time, and a row that adds a level
  to its digest sends the wake in that row's commit, so a run that stops partway has already
  sent the wake for each level it added. A run whose only failures are trial reads still
  finishes and then exits 1.
  A public job scored while its run is still going writes a held score mark on the header
  and asks no build. Its `score_refresh_queue` row is inserted and deleted in the scoring
  transaction, so an ordinary score never shows the family as updating and the page does not
  listen on `scores` for it. The commit that writes the mark also sends
  `leaderboard:<dataset id>` for each rounds header it marks, whether the score projects in
  its own commit or in the score drain. The drain projects one family per commit
  (`_project_families` in `score_projection`), so it sends one wake for each family it
  projects. `mark_family_boards` passes the dataset boards it
  marked to `notify_leaderboard_pages`, which keeps the headers among them. Since
  2026-12-01 (STA-135), both dataset leaderboard GET routes read exclusively from
  `stored_dataset_rounds` and `stored_dataset_round_rows` (never scoring trials live), so
  a mid-run wake serves the stored rows with `scores_updating: true` until the run-end
  rebuild updates the stored rows and sends the next `leaderboard:<dataset id>` wake. A
  run only its runner counts marks no header and wakes no page. A projection savepoint that
  rolls back drops the wake with its mark. Each event invalidates the active reads under that dataset's
  `leaderboard` key through the shared query client and tells the account's other tabs
  to do the same.
- The Vault's REST fallback re-reads when an endpoint's stored status or probe changes. The control
  worker's deadline consumer (`relay_lapses` in `services/relay_lapses.py`) records silent
  relay lapses at the earliest connected relay's `last_seen_at + RELAY_LIVE`, so the status
  trigger emits `endpoints:<user>` even when no CloseProxy arrives. With no connected relay
  it sleeps with no timer until a relay transitions to `connected` (`queue:relay-lapses` on
  `ge_worker_queues`). If a bound Ping or proxy bind restores a relay before the consumer
  records the lapse, its transaction sends `endpoints:<user>`. The Vault's Zero feed sees
  the liveness transition on its display row. A heartbeat that keeps a relay connected
  sends no notice and leaves the display row alone.
- A running job's open log (`JobLogs`) re-reads on `job_log:<id>` and `job:<id>`, plus a
  Refresh logs button. `job_log:` has no table behind it: the worker's event consumer sends it on
  `ge_live_changes` when the bucket announces a write of the job's `harbor.log.tail`, and sends
  `job:<id>` for a write of its `trials.json`, so a page learns of a live trial while it runs
  (`live_relay.job_notice`). A notice during a read leads to one more read after it. A Docker
  run's log is a file on the worker's disk whose writes announce nothing, so there only `job:<id>`
  re-reads it.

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
too, so another tab using the REST fallback re-reads it, as is `quantization_unrecognized`, which a
worker's status read can flip alone (migration `20261129_watch_unrecognized_quantization`). A job's group is found through `run_group_jobs`
or, for a retried slot, through `run_group_attempt_executions` (the replacement job has no
`run_group_jobs` row), so a retry's job, trial and grade writes wake its group too. A
cancel, pause, resume or reopen writes a watched `run_groups` column (`cancel_requested_at`,
`paused_at`, `reopened_at`), and so does a task-version delete that shrinks a group
(`selected_task_count`, `planned_trial_count`), so the group's list row, detail and lineage
re-read on it, and its retry state on a cancel or reopen only (`run_group_retry`, below); a
paused group writes nothing while held, so nothing re-reads it. A
placement decision wakes its group, and a zone stockout wakes each group whose decision is in
that zone's region for that machine shape. A stockout ages out with no write, so a run
group read derives `stockout.zones` and `expires_in_seconds` (the oldest mark's remaining
life on the database clock) from the stored marks, and `useRunGroups` and `useRunGroup`
re-read once when it is up. The Runs list's read of the viewer's own withheld rows
(`useViewerRunGroups`, STA-1516) hears `run_group:<id>` for those rows only and does not re-read
at that expiry, so a lapsed stockout badge on one of them goes with the group's next event. It
keeps the usual catch-up, because a withheld row never says whether anything is still running.
A visible cold read waits up to one second for the stream to cover those subjects
([ADR-0049](../adrs/adr-0049-leaderboard-first-read.md)), avoiding a second `GET /run-groups`
when `ready` arrives first.
The custom benchmark page's settle refresh (`useMembersRefreshOnSettle`, STA-1149) hears
`run_group:<id>` the same way for the viewer's own withheld groups while Zero answers, holds each
cold 50-group page the same way (`useFirstReadsEnabled`), and the other groups' activity reaches it
through Zero.
`dataset_pipeline_runs.publication_dataset_id` is
watched, so the imports page shows Open benchmark as soon as a publish stores it. A
repository source's delete cascades to its imports after the source row is gone, so
`repo_sources` notifies its owner's `repo_imports:` itself; a registry row with no watched
columns gets only the insert-and-delete trigger. The standalone migration `cbcb6d8445ff`
sends `community` from `custom_benchmarks` only for a row that is or was public
(an update `WHEN` that tests both `OLD` and `NEW`), which a registry row cannot express;
migration `6b8e2a41c9f0`, after user-runs revision `8494e917aa03`, installs the
worker's `users` function and update trigger described below.

A team's stored seats are a source since 2026-12-29 (STA-1838, migration
`20261229_trial_team_member_triggers`). A `trial_team_members` row inserted, deleted, or changed in any
column but its key sends `trial:<id>`, `job:<id>` and `run_group:<id>`, the group found as above, a retried
slot's included. A trial with no job sends only its own subject. The three columns that mark no board
(`startup_error`, `trajectory_path`, `trace_digest`) are watched too, since a read of the trial returns them;
the notice names the trial and never the value. When a trial is deleted its seats go after it, so they can
name only `trial:<id>`, and the trigger on `trials` names the job and the group.
Changes to a seat's `activity_state` or `activity_provenance` use the same member
notices. Seat-grade reports and their seat rows queue score refreshes when the
grading trial joins a task; they do not publish raw evidence to Zero.

A campaign comparison (STA-134) marks one pending generation per campaign when its
score pool, start, pinned tasks, carried trials, source publication, or observed levels change.
Each marking transaction wakes `queue:campaign-comparisons`. Its consumer builds and
stores the shared snapshot while the generation still matches. It runs alongside the
follow and publication consumer. Zero delivers the stored payload. The campaign's GET
reads it or answers Building without issuing a mark.

A stored run group row (`okf/architectures/run-submission.md`) has its own asks, since what
a group's numbers are built from is wider than what a page waits on: a cost, a reward or a
regrade outside the group moves the row with no page notice. Each table in `ASK_TABLES`
(migration `e7a2c4b8d15f`, plus `job_provider_phases` from `fcc1fa9bc54b`, which asks only
for the `grader` phase a shipped run tree writes) appends to `run_group_summary_asks` in the writer's commit, and
that insert sends `queue:run-group-summaries` to the worker's consumer. A page still
re-reads on the job's commit, which comes before the pass, so the row's own write sends
`run_group:<id>` and `user_runs:<submitter>` when its digest moves. A pass that changes
nothing sends nothing. Migration `e9cb8dc66a24` (2026-11-14) adds the asks for a campaign
group's stored `newer_version_task_ids`, each asking the Community campaign groups the written
row names, picked by their own columns (`campaign_id` and `custom_benchmark_id` set, no
`comparison_id`, the gate `_newer_versions` uses) and not by what their row holds, so a row
not yet recalculated under version 4 is asked too (2026-11-15, review of #1938): a `campaign_tasks` row inserted or deleted while open, or updated so it enters or
leaves `open` or changes `task_id`, asks its campaign's groups; a `custom_benchmark_tasks`
row inserted, deleted or updated in `task_id`, `task_digest` or `ordinal` (a pushed fix,
or a reorder, since the stored list is in member order) asks the benchmark's campaign
groups. Those two tables ask once per group per statement: the update ask pairs each
statement's old and new rows on `(campaign_id, task_id)` or `(benchmark_id, task_id)`
with a full join, so a pushed fix, which moves `task_id` and pairs with no row, asks. One UPDATE claiming 500 tiles over 14 groups wrote 7,000 ask rows as a row
trigger and writes 14 (7.6 to 23.6 ms against 63.5 to 175 ms, 2026-11-15, one test
database). A `run_groups` row naming `launch_request.rerun_of` asks
that source when inserted with it (`run_group_ask_rerun_source`), row triggers beside the
table's existing asks, since one row names one source. An update of `launch_request` that changes `rerun_of` asks both the
source it names now and the one it named before (`run_group_ask_rerun_source_named`), so a
moved or cleared `rerun_of` gives the rerun's tasks back to the old source's list. The routes
take the update path: `finalize_run_group` inserts and flushes the rerun, then the single and
comparison launches in `routers/run_groups.py` set `rerun_of`. Only a `rerun_of` in the
lowercase uuid text `launch_record` writes and `newer_version_task_ids` compares names a
source, so a plain launch or `task_qa_proposals` adding its proposal id runs no function and
a `rerun_of` in any other form never fails the write on its cast; each matches
`rerun_of` cast to uuid against the uncast `group_id`, an index lookup
(`uq_run_groups_group_id_n_attempts`) rather than a scan. A `run_group_attempt_executions`
update that changes `automatic_retry_decision` asks its group
(`run_group_ask_retry_decision`): a decision that starts no replacement (exhausted or
refused) writes nothing else, and it ends the slot's wait on an automatic retry, during
which the list leaves the slot out, so the slot's newer version joins the list. No `campaigns` ask exists:
ending a campaign cancels each of its groups (`_end`), which asks through the existing
`run_groups` update ask, completing it closes every open tile, and unpublish, archive and
delete end its live campaigns, so no launch check moves the list without one of these asks
(`ROW_ASKS` note in the migration; `test_ending_the_campaign_empties_the_stored_list`).
Every column that `RETRY_TABLES` (`f0d2dd002eee`, the `run_group_retry:` subject) triggers on
and the list reads also gets a summary rebuild. Most ask directly: `status`, `terminal_status`,
`purged_at`, trials, trial rewards, `jobs`, attempt and current-execution `job_id`,
`cancel_requested_at` on the group, and `automatic_retry_decision` here. The rest are always
written in the same commit as a column that asks. These are a job's failure stage, reason and
retryable flag, written with its `terminal_status` or `status`
(`_checkpoint_runner_classification` and the worker's `fail_*`), a job's own cancel stamp on a
failed job only with the group's cancel (`cancel_run_group`), the group's `reopened_at` with
its `cancel_requested_at`, and a current execution's `attempt_number` with its `job_id`. The
list does not read `retained_output_ref`, `job_gateway_routes`, or a job's `finished_at` (that
column decides only a cancelled run, never a failed one).

The owner's compute usage reads work the same way (migration `c7d2e5a19f43`,
`okf/architectures/compute-usage-metering.md`): inserts on the books append to
`compute_usage_number_asks`, `compute_usage_day_asks`, `compute_usage_month_asks` and
`compute_usage_view_asks`, which send
`queue:compute-usage`, and the control worker of a build that registers the consumer rewrites
the stored rows. This repository has no such consumer since STA-1061 slice 1.8, so in a
public-only build the asks stay in their tables. The consumer waits on that notice alone, drains what waits at start and after a reconnect, and
retries only a failed pass, on a backoff that doubles with no ceiling; a pass that finds another
worker holding its rewrite lock counts as failed. No reconcile row wakes it
(the `compute-usage-asks` row went on 2026-11-17, PR 35a): the next ask's own insert sends the
notice and ends a long wait, so after an outage the next try can be as far off as the outage was
long. Nothing on the page subscribes to it.

A campaign follow that fails after its score commits leaves an ask the same way (revision
`c2f0a5b1d7e3`, 2026-11-24, `okf/architectures/campaigns.md`). The score's commit appends
one row to `campaign_follow_asks`, naming its jobs, task families (revision `c3a9e4f1b726`)
and moved campaigns, and the row's trigger sends `queue:campaign-follows`. The job and family
inputs include outside scores that can fill open tiles. A fork return with an existing score
names the parent family even when that family has never run. A benchmark close that would
carry a direct or returned Library score without its source fence records an ask for its
member families. A recount of a complete unpublished campaign also writes an ask in its own
transaction. The worker's control
consumer `campaign_follows` first commits the follow and recount, retaining one publication ask
per eligible campaign, then publishes in a fresh transaction and acknowledges the ask. A
blocked or split campaign rests until an event asks again; a failed publish keeps its ask for
the failure backoff. A start or reconnect drains what waits, with no stale-row pass. A
benchmark withdrawal follows existing carried tiles in its own transaction, locking the
affected campaigns before the tiles and re-reading visibility after the locks. A failed
family-named follow replayed by `finish_ask` passes `withdrawing=bool(families)` so it
takes the same ordered pass against a concurrent benchmark close; live task-visibility,
version-delete and repoint withdrawals already serialize with a close earlier on the
benchmark's row or Analyze owner lock. Nothing
on the page subscribes to this queue.
<!-- Review finding shown invalid: task deletion (`task_deletion.py`) calls `project_then_mark`,
     whose `_drain` runs `analyze_stats.lock_family_owners` (`_holdings` by `(Task.org, Task.name)`),
     taking the Analyze owner lock on every benchmark holding any version of that family, including another holder being closed. -->

A comparison's measured verdict is kept the same way (revision `d5a31c7e9b24`, 2026-11-24,
`okf/strategy/ge-analyze-implementation.md`). `follow_comparisons` appends one row to
`comparison_asks` in the score's commit when its comparison lookup fails (naming the jobs) or
a measure fails (naming the comparison), and a run end that no score event reports, such as an
automatic-retry decision that leaves no replacement or a cancel of a group whose last job
awaits its retry, appends one naming the comparisons of the jobs it settles
(`ask_after_retry_decisions`). Every scheduled retry decision of a comparison's job writes one,
including a decision that started a replacement, which the consumer then releases. The
operator-retry credential refusal (`run_group_retries.py`) writes none. An uncancelled
operator retry cannot act on an undecided automatic failure, so its refusal cannot be that
failure's first settlement decision. The row's trigger sends
`queue:comparison-asks`. The worker's
control consumer `comparison_asks` finishes a comparison's asks together in one commit: it
locks the ask and every ask naming one of its comparisons in one statement, in id order,
key-shares the comparison's run groups, takes the score locks of their families
(`lock_families`, the lock a score drain of any of its jobs takes first), measures each
comparison once in a savepoint of its own and deletes the asks. The groups come first, in lock-stage
order (rows, then families), because a verdict insert key-shares them: an operator retry that
holds one waits at that key share instead of deadlocking with the measure. A score drain still
takes its families before its verdict inserts. A comparison that fails keeps its older rows
and holds back none of the others in its ask. The consumer updates the ask in place, which sends no wake because the trigger
fires on insert only, to name only the failed comparisons, and the pass reports the failure. A comparison that is still running, or whose
last job awaits its retry decision, is released with no failure, and its own retry decision or
cancel asks again. An ask that fails as a whole, or whose comparisons fail on every attempt,
stays and is retried on `serve_asks`' backoff (1 to 30 seconds), as the sweep retried it every
five minutes; no cap bounds it, and the pass goes on to the asks behind it. Asks are
merged when finished, not when inserted: the pass locks the ask and every ask naming one of
its comparisons, measures those comparisons once and keeps the first ask, narrowed to the
comparisons that failed, so a measure that always fails costs one measure per comparison per
pass, not one per event. An ask that shares a comparison only with a merged ask, not with the
triggering one, is finished on its own, so that comparison is measured again in the same
pass. An ask that names only jobs (written when the comparison lookup failed) merges with
no ask, so a direct ask for its comparison measures it again. An ask that fails as a whole,
before any comparison is measured, keeps every ask it was merged with; each later ask among
them retries it in the same pass, and the pass rests the backoff either way. An ask a
score event commits after the consumer locked its asks is not in that set, and the next pass
measures it. The cost in production is reasoned from the code, not timed. Nothing on the
page subscribes to it.

An open comparison card in Runs, Analyze or Task QA follows
`run_group_verdicts:<group id>` for each group it displays. The API checks the group's
evidence access at subscription. A notice makes `ComparisonVerdicts` refresh that group's
REST query for the current reader, even if the last answer was empty. Siblings with a
known comparison id share a query key, so one batch refreshes it once. Without that id,
each group has its own key. Unrelated comparisons keep their answers. REST still withholds
a measure if the reader lacks access to any contributing group or trial. An ordinary
`run_group` notice does not refresh verdicts.

Revision `b87101c4f62e` sends these notices on insert, delete or any changed column of
`comparison_verdicts`. A measurement rewrites `computed_at` even when the numbers stay
the same, which can change the order of results on an issue. Each member reads the whole
comparison, so the trigger names every group in the old and new comparisons and both
endpoints of the old and new rows. That includes a group already gone in a cascading delete.
For each origin linked to an issue it also sends `benchmark_analyses` for the issue's
custom benchmark or dataset. The open issue list then refreshes even if the issue state
stays the same. Deleting a baseline can remove the origin first, so an origin delete
also notifies the issue's benchmark using the old issue id. Analysis-only origins have
no issue list to refresh. Postgres folds repeated notices in the same transaction.

A stored leaderboard page's keys are asked for the same way (revision `f4b8d2e6a371`,
2026-11-30, STA-74). A page key drop that takes no lock, and the `task_keys` trigger that
narrows a page, append asks to `analyze_page_key_asks` in the dropping commit (a row names
a board, a benchmark or a task), and the row's trigger sends `queue:analyze-page-keys`. A
change to an account's stored list (`users.permissions`) appends an ask naming the account
the same way (row trigger `analyze_page_keys_account`), after deleting the account's own
page and board keys when the list lost a key (revision `a5c9e1f3b7d2`). The
worker's control consumer `page_key_asks` reads every ask, takes the board key lock, lists
the boards those asks cover, makes their page keys the calculated ones, keys each asked
account's own boards and pages again and deletes the asks it read, in one commit
(`okf/architectures/zero-display-sync.md`, Stored page keys). A pass that fails keeps its
asks and is retried on `serve_asks`' backoff; no cap bounds it. Nothing on the page
subscribes to it: the page receives the key rows through Zero.

The same wake also serves `public_analyze_asks` through a separate `serve_asks`
consumer in `page_key_asks` (STA-1034, revision `1034ad5e001a`). Pass five of
[ADR-0054](../adrs/adr-0054-deferred-settlement-lock-order.md) records changes to
coverage, access, marks, score queues, grades and reports. An insert or generation
update wakes the worker. Registering a new input requests a fresh snapshot. A request a
newer score change moved during the pass gets its answer stored and stays for the next
pass, which that change's own wake starts (STA-1542).
A failed transaction leaves work for failure backoff, restart or reconnect.
[ADR-0061](../adrs/adr-0061-public-analyze-boards.md) describes the publication race.
Since STA-1034-P2Z the answer reaches a published benchmark's page through Zero, not an
event. The page keeps its `benchmark_analyses` subscription under every source, so the
stream does not reconnect when the source changes, and a report event there reads
nothing while a grant or a waiting outcome answers, because only the API's status read
is enabled.

A third consumer on `queue:analyze-page-keys` drains
`public_benchmark_round_asks`. Pass 3 requests a new Run scores answer
when it withdraws a grant. Registering new inputs advances the request
sequence and wakes another pass
([ADR-0126](../adrs/adr-0126-public-custom-benchmark-rounds.md)).

An insert or update of `analyze_reader_page_asks` sends the same
`queue:analyze-page-keys` wake. The independent reader grant consumer seeds
missing grants at startup and drains on startup, reconnect and notices. A new
watch advances the ask before the next admission snapshot. The publisher
acknowledges each board's generation in its own commit
([ADR-0129](../adrs/adr-0129-reader-page-grants.md)).

A custom benchmark's ordinary readers' stored answer is asked for the same way (revision
`0f5f56b23476`, 2026-12-16, STA-878c, `services/reader_changes.py`). Each table the readers'
scope reads has its own trigger function (`capture_reader_change_<table>`): an update that
changes a compared column appends one `reader_change_asks` row per row, an insert or delete one
per statement with rows, in the writer's commit, and each sends `queue:reader-changes` on
`ge_worker_queues`; a TRUNCATE appends an `everything` ask. The worker's control consumer `reader_change_asks` reads every ask, routes each to a
`reader_change_debts` row per benchmark it can move, deletes exactly the asks it read and
asks those benchmarks' rebuilds, in one commit; the rebuild's reader step deletes the debt
it rewrote (`okf/architectures/analyze-board.md`). A pass that fails keeps its asks and is
retried on `serve_asks`' backoff. Nothing on the page subscribes to it.

A custom benchmark's stored behind-forks flag (`custom_benchmark_behind_forks`, revision
`f3b9c4d8e201`, 2026-12-01, STA-139) works the same way (`services/behind_fork_state.py`).
Statement triggers on `custom_benchmarks`, `custom_benchmark_tasks`, `tasks`, `task_shares`,
`custom_benchmark_shares`, `task_run_returns`, `fork_catchups`, and `users` seed any missing
row (`owner_id`, `has_updates = false`) and append benchmark asks to `behind_fork_asks` in
the writer's commit, whose `AFTER INSERT` trigger sends `queue:behind-forks` on
`ge_live_changes`. The table holds no foreign key on `custom_benchmarks` to avoid
`FOR KEY SHARE` locks during task and share writes; an `AFTER DELETE ON custom_benchmarks`
trigger shares the refresh advisory lock in id order and prunes deleted rows. The worker's control consumer `behind_fork_asks` wakes on
`queue:behind-forks` through `serve_asks` (with no timer), recomputes `has_behind_forks`
for each asked benchmark's owner under an advisory lock in id order, upserts
`(owner_id, has_updates)` only when changed, and deletes the asks read in one commit. Nothing
on the page subscribes to `queue:behind-forks`: the owner's header receives the row via Zero.

A new campaign reservation or a changed unbound claim deadline sends
`queue:campaign-expiry` in the owning commit. The row retains its deadline across a
restart. A control worker recovers due work when it starts or reconnects and waits for
that subject or the nearest deadline. Workers sharing a database recheck the generation
under row locks before changing it. With no pending deadline the worker waits for a
notice. A failed pass leaves the rows available for failure-only backoff.
An error on one campaign ends that pass before later campaigns. The consumer retries
after its backoff, while the compatibility sweep leaves the remaining work to its next pass.

A stored run row works the same way (revision `577af28f5169`, 2026-11-14). Each table in
`services/run_list_rows.py` `ASK_TABLES` appends to `run_list_asks` in the writer's commit,
once per run per commit, and that insert sends `queue:run-list` to the worker's
`run_list_rows` consumer. A run write the calculator reads, such as a status change, so sends
`queue:run-list` on the live channel beside the run's page subjects. A row's own write sends
page subjects too (revision `8c3e5a17d924`, 2026-11-15): the `live_change_write` trigger on
`run_list_rows` fires per row on an insert, a delete, or an update that names `digest`, and
sends `job_stage:<job>` and, unless the submitter is NULL, `user_runs:<submitter>`. The pass
writes the row after the run's own commit has already told pages, so a page that re-read on
that commit hears again when the stored values land. An update that does not name `digest`
sends nothing; the pass's upsert always names it, so a rewrite with the same digest sends
too (Postgres's `UPDATE OF` rule, read from the migration and not tested).

Credential inserts, deletes and supported changes to displayed metadata send
`credentials:<owner id>` at commit. The owner's Vault and judge catalog REST fallbacks,
agent roster and a workflow's settings page (STA-1441) re-read, and other users cannot
subscribe. The credential PATCH
keeps provider and kind fixed. Direct SQL changes to those two columns send only the
internal `queue:credential-display` wake for display repair. A legacy insert or
change to a health input schedules the same repair. Last-used-only and unchanged
writes send neither subject.

| Kind | Key | Who may hear it |
|---|---|---|
| `job`, `trial`, `run_group` | row id | the `sync_reads` read rule of the same name |
| `job_log` | job id | the `job` read rule (`SAME_RULE`): the log of a run on GCP Batch was written |
| `job_stage` | job id | the `job` read rule (`SAME_RULE` in `live_changes.py`): a run's stage, cancel request, error or finish moving |
| `run_group_verdicts` | run group id | the `run_group` read rule (`SAME_RULE`) for comparison verdict changes |
| `run_group_retry` | run group id | the `run_group` read rule (`SAME_RULE`): a write that can change the group's retry state |
| `analysis` | row id | the REST read (`analysis_facts`) in any status, from `REST_READS`: Zero's rule serves only ready, indexed analyses, and a page waits on a queued one |
| `benchmark_analyses` | benchmark or dataset id | the REST read (`_rest_readable_benchmarks` in `REST_READS`): published datasets and readable custom benchmarks (`benchmark_access(..., edit=False)`). Sent by `notify_benchmark_analyses` on commit when an analysis is uploaded (`store_analysis`), launched (`launch_plugin_run`), finished (`file_plugin_result`), or deleted (`delete_analysis`) for any `run_group`, `jobs` (via `credited_membership`), or `round` report belonging to that benchmark, so every viewer with its Analyze history open sees another author's new or deleted report without polling. Since 2026-12-01 (STA-76) the `improvement_issues` trigger sends it too, for the issue's own benchmark or dataset, on an issue's insert, delete, or change of `state` or `dismissed_reason`, and `project_findings` sends it whenever it projects a report, for every benchmark or dataset whose report history includes it (`benchmark_analysis_owners`), a jobs report spanning several included, and since STA-111 for the owner of every stored board (each `analyze_stats.BOARD_OWNERS` table) that counts a run, by regrade root, the report assessed, so a dataset board counting another owner's run by task hears it, on projection and on deletion (whose owners are read before the rows go) (`test_benchmark_analysis_owners.py`) (a verdict can leave both watched columns as they were, and since STA-111 the attempts it writes carry the invented-claim assessment); the Analyze panel's issues list follows both, and the Analyze board's status read follows this subject so the viewer's `invented_claims` count moves when a report is projected or deleted. The wake reaches every viewer who may watch the benchmark, including for a report that viewer cannot read; it carries no report data and the refetch still filters through `analysis_facts`, showing them nothing new. A jobs report uploaded over a regrade job before `TrialOutcome` records `root_agent_job_id` misses this wake and is not yet listed by `_benchmark_analyses_filter` (which uses the same `credited_membership` relation); 0 production analyses have hit that window as of 2026-11-28 |
| `harbor_checks` | task id or draft id | the REST read from `REST_READS` (2026-11-11): `visible_to` for a task version, the draft read rule for a draft (`authoring.readable_drafts`): one set-based query on `task_drafts` drops unknown ids and admits the viewer's own drafts (any, for an operator), so only another author's draft takes the per-draft base-task check. `harbor_check_runs` sends it when a run is queued or deleted and when its `passed` or `recorded_at` moves; a draft's subject is its draft id, so one subscription covers every revision |
| `trace_folder` | trace folder id | the REST read from `REST_READS` (2026-12-04, STA-284): `readable_trace_folders`, which checks access at subscription time for owners in every role, shared readers who are neither admins nor devs, and every admin for the [collected refinement sessions](trace-data.md#refinements-sessions-collected-for-the-admins). Sent by `notify_trace_folder` when the owner creates, renames, shares, unshares or deletes the folder, deletes a group in it, or links or unlinks its repository, and when a linked repository is removed (2026-12-22, STA-1419). `remove_trace_folder` sends it for the collection when that held runs of the removed one. Upload finalize and the conversion worker also send it when they add a group or change its status. See `trace-data.md` |
| `trace_run` | live workflow run id | the REST read from `REST_READS` (2026-12-22, STA-1139): `readable_trace_runs`, the `trace_folder` rule applied to the run's workflow. Sent by `notify_trace_run` when a run or one of its sessions starts, ends or reopens and on each stored batch. See `trace-data.md` |
| `refinement` | workflow id, optionally followed by a round id | whoever may read the workflow, by `readable_trace_folders` (`guarded` kind; `PARTED` in `live_changes.py` reads the workflow out of a round's key). The first form changes with anything in the workflow's refinement, the second with that round. Sent by `notify_refinement` when the refinement service or one of its jobs says so through `/internal/refinement` (2026-12-22, STA-1390, [ADR-0092](../adrs/adr-0092-refinement-job-admission.md)), by the control worker for each answer to a [run-ended event](trace-data.md#the-run-ended-event-sta-1364), and by the app for an owner's press, a logged event call, a saved or cleared sign-in or key choice (STA-1441), and a saved, cleared or handed-over staged setting (STA-1775); the workflow list, its runs and its settings page re-read on it |
| `refinement_evals` | user id | that user (`self` kind): one of their evals changed, without saying which; sent like `refinement`, and by the app's own cancel route for the person who pressed it. Successful or uncertain Eval Planner draft presses also send this notice (STA-2072, STA-2095); trace search and the three Planner previews do not. The app also notifies the owner when it closes a workflow or queues a lane removal. The worker notifies the owner when lane removal completes. These notices refresh the Retry and Resume forms on open eval pages. The list of evals and one eval's page read again on it (STA-1394). A stored EDD board change, including a repository scan, board generation or repository removal, sends it for the owner even on an unreadable 200 ([ADR-0133](../adrs/adr-0133-hosted-edd-whiteboard.md)); a brief, a validation and a scaffold preview do not. [Saved artifact](trace-data.md#routes-and-access) archive saves and other library writes notify the owner once on a change header, a 200 even with an unreadable receipt, a 5xx or a failed service call (STA-2084). A direct State Pack finalize notifies on the companion's `evals` header or an ambiguous reply. Open, target, cancel and an ordinary finalize replay are quiet (STA-2133) |
| `refinement_models` | user id | that user (`self` kind): their model catalog changed or a model change may have been saved. The owner's workflow and lane settings and the settings read on the eval form re-read on it (STA-1631) |
| `refinement_cards` | user id | that user may subscribe. On delivery their current workflow-list access is checked against the internal candidate workflows. The public notice says the list changed and names no workflow (STA-1651) |
| `user` | user id | that user: their jobs, run groups and analyses |
| `user_runs` | user id | that user: their runs appearing, finishing or going, kept apart from `user` so a run list does not re-read on a job's other columns |
| `gateway_call_deletion` | user id | that user: changes to their call-record deletion status, including completion or requeue, when the Settings page falls back from Zero, and immediate cutoff wakes for open Settings > API keys run-calls panels (STA-510) |
| `credentials`, `endpoints`, `listings`, `repo_imports`, `skill2env` | user id | that user, kept apart from `user` so a busy run wakes none of these pages; `useRepoImports` subscribes to `repo_imports` only on REST fallback while Zero streams live progress (`okf/architectures/zero-display-sync.md`); since 2026-11-21 no web page subscribes to `skill2env`, which the API still sends |
| `gateway_calls` | user id | that user alone (`self` kind, no admin bypass; STA-774 / ADR-0029): statement-level `AFTER INSERT`, `AFTER UPDATE` and `AFTER DELETE` triggers on `gateway_call_records` (`20261211_gateway_call_records_live`) send `gateway_calls:<user_id>` once per affected owner per statement so live tailing clients and the Settings > API keys run-calls panel (`liveSubject.gatewayCalls`, STA-510) re-read `GET /settings/gateway-calls/records` without polling |
| `sandboxes` | user id | that user alone (`self` kind in `LIVE_KINDS`, no admin bypass; STA-1190): authorizes subscriptions to `sandboxes:<user_id>` on `/live/stream` so `se sandbox build`, `create` and `run` re-read `GET /sandbox-setups/{id}`, and after a launch `create` and `run` re-read `GET /sandboxes/{id}`, on `ready`, `resync` and matching `message` wakes without polling (database triggers and senders live in the hosted service) |
| `trace_folders` | user id | that user: a trace folder of theirs created, renamed, deleted, shared to them or unshared from them (2026-12-04, STA-284), queued with `trace_folder` by `notify_trace_folder` for the owner and every sharee |
| `scores` | none | any signed-in viewer: the score drain finishing, or a custom benchmark stored-rounds header replacement (`_write_stored_rounds`, which since STA-868A / [ADR-0058](../adrs/adr-0058-custom-benchmark-rounds-freshness.md) also writes deferred `coverage_*` freshness fields fed by pass-3 `run_group_revisions` triggers without changing the `scores` notification). Statement triggers (`a512af7012c9`, STA-121) queue job-scoped score refreshes for matching gateway calls on insert or relevant backfill update. Late samples and session anchors reach Analyze through the existing drain. The new projector also marks retained samples with missing TTFT on startup. |
| `lane_readiness` | none | any signed-in viewer: this deployment's runner policy selection or stored readiness result changed |
| `docs` | none | any signed-in viewer: publication and public contributions |
| `docs_drafts` | none | Admin and Dev operators: documentation draft changes |
| `pipelines` | none | any signed-in viewer: the pipelines page lists every run |
| `community` | none | any signed-in viewer: a published custom benchmark changed or was unpublished; the Community list uses this for search or REST fallback, while Zero keeps the unfiltered list current |
| `platform_models` | none | any signed-in viewer: a stored platform listing a roster or judge read had already answered with changed; sent by `refresh_platform_catalogs` (no table trigger) when a stored public list or a gateway `/model/info` listing changed, and by `scripts/dev_db.py` when an isolated stack's seed stores a first gateway list, queued with `notify_platform_model_pages` in the same commit as the `platform_catalogs` or `gateway_platform_catalogs` write (an unchanged write sends nothing), also sent in a harness release sync transaction when its live version list changes; picked cards hear it through `usePickerRoster`, including with Zero, while `useAgentRoster` handles the REST fallback; also heard by `useJudgeCatalog` and the vault's roster read |
| `leaderboard` | benchmark or dataset id | any signed-in viewer (`open_id`: the key must be a row id): a stored leaderboard page of that owner was written, a dataset's rounds header was built or deleted, or a held score mark was written on that header (a public job scored in a run still going); `notify_leaderboard_pages` also sends a dataset's subject when a name, analysis link, effort level or round id its leaderboard reads changed |
| `benchmark_groups` | benchmark id | viewers `benchmark_access` lets read the custom benchmark (`guarded` kind: a `rest` read asked again before each delivery): a Standard or Model group was saved or deleted, or a member added, dropped, moved or repointed |
| `comparison_definition` | owner UUID, optionally followed by recipient account | the public dataset form uses `open_id`. The recipient form uses the same exact account check as `user:<id>`. |
| `activity` | none | the owner alone (`owner` kind): Settings > Activity |
| `refinement_sessions` | none | the role `admin` alone (`owner` kind): collecting the [refinement sessions](trace-data.md#refinements-sessions-collected-for-the-admins) was turned on or off; `turn_collecting` sends it. It names no row, because the first time makes the row |

`20261210_live_gateway_call_deletion` notifies the row's owner on insert/delete and when
its generation changes on update. GET and POST expose that generation, so the Settings page
can keep a newer answer even when a REST response races the worker or replica. The subject
carries no record data and follows the same `self` rule as `user_runs`.

`20261127_live_lane_readiness` sends `lane_readiness:<deployment>` at commit from
`runner_preparation_policies` and `runner_contract_checks`. A check sends the notice when
its completion, refusal reason or binding to the selected policy changes. A pending claim
or an update to the timestamp or digest alone sends nothing. The API's shared listener (`main._receive_live_change` delegating to
`live_changes.receive_live_change`) drops notices for other deployments and sends bare
`lane_readiness` to its own subscribers.

Migration `20261107_live_leaderboard_pages` sends `leaderboard:<id>` when a leaderboard build
finishes: a trigger on `analyze_board_parts` fires when a board's mark (part `["stale"]`) is
deleted and looks up its owner in the stored-page tables (`analyze_group_stats`,
`analyze_dataset_stats`, `analyze_model_stats`, `analyze_dataset_model_stats`), and a trigger
on each of those tables fires when a row is deleted (a build that stores nothing, for
unavailable tasks or runs or no active owner, deletes it, and its mark with it).
Migration `20261127_live_rounds_header_built` adds `stored_dataset_rounds` to that lookup
and the delete trigger, so a dataset's rounds lap sends `leaderboard:<dataset id>` even
when no saved group compares it (the header's mark clears in the commit that writes its
rows; an update of the header is not a delete, so a lap sends once). Migration
`20261216_stored_dataset_round_withdrawal` (STA-1018, ADR-0053) adds
`live_leaderboard_published_change` on `stored_dataset_rounds` (`AFTER UPDATE OF published`,
`WHEN (OLD.published IS DISTINCT FROM NEW.published)`), sending `leaderboard:<dataset id>`
immediately when a write transaction withdraws a header or a rebuild republishes it. A save's
marked placeholder sends nothing. A leaderboard answered Building waits on it and reads its page once more
(`okf/architectures/analyze-board.md`). Its kind is `open_id`, which `readable_subjects`
admits for any viewer when the key parses as a row id; the subject carries no content, so it
shows only that some page of that owner was rebuilt or that a held score mark was written on
its rounds header. An `open` kind admits no key at all.

The Standard and Model groups writers send `comparison_definition` in the transaction
that changes the saved definition, including the campaign writer that updates the public
Community group. Saving the same definition sends no definition wake. A first save can
send a wake before any page is built. A public dataset setup names the dataset. Personal
dataset setups name their creator, and custom benchmarks name the owner and current
explicit grantees. For a custom benchmark the same call also sends
`benchmark_groups:<benchmark id>`, which reaches every other reader: an operator without
a share, an organization member, and any signed-in reader of a published benchmark
(STA-970). The Standard and Model group lists and an open Model editor follow it.
Analyze's Model rows do not, since a Model save rebuilds the page and that
completion wakes them. Repeating the same owner and recipient in one transaction sends one
notice. A custom benchmark member add, drop or version repoint sends the same
wakes even before the first Model group exists, and a member reorder that
moves any member's place sends it too, so an open editor's choices read shows the new
order. The rewrite sends nothing when it neither drops a member nor writes an ordinal; a
drop sends the wake even when no survivor moves, and so does closing a gap a task deletion
left, because that gap still moves a member's place. `_rewrite_members` notifies on a drop
or on the row count of its one ordinal UPDATE. Share deletion and Edit-to-View downgrade
name only the old recipient in the transaction that changes the grant, and send no `benchmark_groups`. An open custom
benchmark detail follows its viewer's recipient subject on every tab for View and Edit
access. It rereads that account's exact benchmark detail key and refreshes its member list
when the list is active. These reads run independently so a member read cannot delay
access checks. The stream delivers no definition or access data. REST applies the current
access and refuses a viewer whose access ended.
If the same recipient moves from Edit to View, the detail closes edit forms and
restores saved content across its tabs. A reread that keeps Edit preserves drafts.
An archived detail can mask Edit without changing the grant, so it does not trigger
this reset or its share warning.
Private definition saves send no open `comparison_definition` or `leaderboard` notice
from the save itself.
When a completed page changes, its Standard or Model reader lets earlier metadata requests
settle before reading that page's summary and any open Model editor's choices again.
A stored page that arrives before its summary has been read marks just that summary
stale, so enabling the read fetches once instead of showing an older group list.
Analyze's active Model rows query listens to the viewer's own definition subject, as its summary
does, and to the owner's leaderboard completion. Both can re-read the rows key, even if the
last page was settled. A completion during the definition read is carried into its next read.
When custom SE Analyze uses REST for ownership, the one read follows the viewer's
recipient definition subject and user_runs subject. Ready catch-up and changed subjects
use the shared one-at-a-time reread. A complete Zero source list carries ownership
changes through its own row updates.

Migration `20261106_live_user_runs` adds one function, `live_user_runs()`, which sends
`user_runs:<submitted_by>`. Its registry, `USER_RUN_TABLES`, triggers it on insert and delete in
`job_submissions`, for harbor runs only, and `run_groups`, on an update of `finished_at` or `purged_at` in the first, and
on the second's five `LIVE_TABLES` columns: a settled group has no `run_group:` subscription, and
a task deletion shrinks a group in a commit after its runs have gone. Run lists subscribe to it,
and keep `job:` or `run_group:` subjects for rows still moving, so a list re-reads at most once
per finished run plus once per move of a row it shows. A list filtered to an active status or
sorted by status stays on `user`: a run starting adds a row to the first and reorders the second,
which `user_runs` leaves out and a listed job cannot announce for a row off the page. `finished_at` is the last write of a run's
end, after result ingestion, so that read sees the final row. `/runs/by-tasks` serves graded runs
only, so it needs no per-job subject. The forked draft's gate run keeps `user`: it is one page, and
it listens only while its gate is active.

Migration `20261107_live_job_stage` adds `live_job_stage()`, which sends `job_stage:<job_id>` when a
harbor run moves a column its row re-reads REST for: `external_ref` or `wait_reason` (its stage
chip, `sandbox_stage`), `cancel_requested_at`, `last_error`, or `finished_at`, the finish signal
`user_runs` also uses, whose read brings the row's final fields; any other status move sends nothing.
`user_runs` reaches only the run's owner, so this is how a finish reaches another viewer of a public
run. While REST is a list's source, `useRuns` and `useActiveRuns` read each listed run's status from Zero (`jobs.viewport`, through
`useZeroJobs`), laying it over a REST row that is still active and dropping that row's stage until
the next read; the replica's `started_at` comes with it when REST had none, so a start costs no read,
and a settled REST row is never moved back by a replica behind the read. While the replica
is connected an active row subscribes to `job_stage:` instead of `job:`, from before its rows arrive,
so the stream does not reopen when they land; a run the delivered rows leave out keeps `job:`, and a
disconnected or absent replica puts every row back on `job:`. The subjects follow the REST row, not
the overlay, so a replica showing a run finished keeps its subject until the finish read settles it. `external_ref` and `last_error` stay unpublished,
so those fields stay REST's: `external_ref` is in the run's owner part (`RunOwnerPart`), which
`run_read` lays only over an owner's or an admin's read.

While the replica answers a list (2026-11-15), `useRuns` and `useActiveRuns` make no REST page read and
hold no `job:`, `job_stage:`, `user:` or list `user_runs:` subscription: a run finishing arrives as the
replica's next window. A window holds no run-event subscription at all, since it reads no count and no viewer read. A search keeps REST's page and its list subscription (the list rule above), so a run that starts or stops
matching joins or leaves the page and its total. While `runs.byIds` answers or is awaited for its ids, the search holds no `job:` subject. It holds a `job_stage:` subject instead, one for each run still active in the page under a status filter or sort. When `runs.byIds` is neither answering nor awaited, the `job:` subjects of the page's active runs come back. A revocation of another person's run reaches the viewer on no subject, so the search hears it as the replica's complete answer leaving out a different set of the page's ids, and re-reads REST once for each such change (2026-11-21, SEC-1993; `okf/architectures/zero-display-sync.md`). A page REST reads sorted by reward, a search or a list, holds a `job_stage:` subject for every run it lists (2026-11-17), whatever the replica does: answer the rows, stay silent past the deadline, go offline, lose its grant or be absent. A regrade rewrites a finished run's reward and reaches another viewer only as that job's stage event (`job_stage:` names one job, and `user_runs:` reaches only the run's owner), so a run off the page that is regraded into it by its new reward is heard on no subject, and the page shows it at its next re-read. A list the replica answers holds none of these subjects. One run regraded into its top 50 showed there at once with no REST read, in one walk on one local stack (2026-11-17) that wrote the regrade by hand and ran no test: observed once, not proven. The extra subjects are at most one page of runs (`RUN_PAGE_SIZE`); no cap is added. `SORT_REORDERED_BY` in `web/src/data/runs-hooks.ts` says what reorders each sort (submit time: nothing; status: a status moving, heard on `user:` and each active run; reward: a regrade), so a sort added to `RunSort` fails `tsc` until it is classified. Nothing else changes for REST: where no replica is mounted, a signed-out visitor and a query Zero does not
take (`okf/architectures/zero-display-sync.md`) keep the subjects above, and a page sorted by submit time or status holds no stage subject for a finished run. A mounted replica that is not
connected makes no read and holds no subscription while it has rows for the page to show, and those rows stay. A page with no row shown yet reads REST, page size and offset included, as it does with no replica; `zeroWillAnswer` in `web/src/lib/zero-connection.ts` decides whether the replica will answer.
<!-- Review (#2004 round 1), shown invalid: the search's status stage subjects and the REST fallback are existing code (searchStageSubjects, zeroWillAnswer); #2004 only moved the first into a helper. -->


Migration `20261114_live_run_group_retry` sends `run_group_retry:<group id>`, a narrower
`run_group:` for a group's retry state, and `20261115_retry_state_missed_wakes` replaces
its triggers (its downgrade rebuilds the first set exactly). The current registry,
`RETRY_TABLES`, watches the independently changed columns `read_run_group_operator_retry_state`
and its helpers use after insert: a job's `status`, `finished_at`, `cancel_requested_at`,
`terminal_status`, `failure_stage`, `failure_reason`, `failure_retryable`,
`retained_output_ref` or `purged_at`; a trial's `job_id`, `finished_at`, `exception_type`,
`harbor_payload` or `task_id` (a Regrade joins its task by it and `recorded_version_refusal`
reads it; the ingest upsert at `results.py:2445` can set it after the insert); a reward's `dimension` or `status`; the group's `cancel_requested_at`,
`reopened_at`, `launch_request` (which names the group and, for a rerun, its `rerun_of`
source, whose newer versions leave out the rerun's tasks; the whole column, though a QA
evaluation's `qa_proposal_id` then wakes its group once) or `campaign_id` (its foreign key
nulls it when the campaign is deleted, for example after a start whose last
commit landed but whose acknowledgement was lost (`start_campaign`); the campaign's
own triggers then find no group to name); a
benchmark member's `ordinal`
(the order newer versions are listed in), `task_id` or `task_digest`; a campaign tile's
`task_id`, or its `state` entering or leaving `open`; a campaign's `status`; an execution's
`job_id`, `automatic_retry_decision` or `replaces_trial_id`; a current execution's
`attempt_number` or `job_id`; the `grader` provider phase's `output_digest` (a local lane's
shipped run tree, which lets a void trial regrade instead of rerun; when the worker's upload
fails, `docker-output-backfill` writes it after the job is terminal; a remote lane's other
phase reports wake nothing, since the read checks the `grader` phase only); and an insert or
delete in any of those tables or in `jobs` (Harbor's row, which ends a recoverable result)
and `job_gateway_routes` (which stops a Regrade). `20261122_retry_watch_source_proof` adds
an update trigger on those last two and watches the source-proof reads: a job's
`n_total_trials` (a source's planned trials decide whether its answered calls prove one)
and a route's `judge_model` (a judge on the agent's own gateway withholds that proof).
Every retry trigger fires once per
statement and reads its transition tables: an update pairs each new row with its old one by
the table's primary key and wakes only for rows where a watched entry's value changed. A
registry entry is a column or an expression led by its column (`state = 'open'`).
The local-lane regrade also reads `trial_name`: ingestion writes it with the watched
`harbor_payload` in the same upsert, and the real-ingest test holds that coupling and wake.

A job's, trial's or reward's write names the groups of its job and, for a trial-page
regrade (which joins no group), the groups of the trial it regrades. A member or campaign
write names every group on its benchmark or campaign, compared and cancelled ones
included, with no cap: Run again reads the members for each of them, and a pinned tile
retries a cancelled group's stopped slot. A tile write names only the campaign's groups
with a slot for the tile's task or an older version of it, since the read asks a tile
about no other task: whether it pins a slot's exact task, and whether its newer version is
open to offer. A tile's insert or delete wakes them in any state, because it pins or unpins
the task; an update wakes them only when `task_id` changes (a tile moves only to a newer
version, `follow_new_versions`) or the state enters or leaves `open`, so a claimed tile
running or finishing wakes nothing.

A trigger first reduces the rows its statement touched to the fields its subject query
reads, so a member reorder looks up its benchmark's groups once and sends each group's
subject once. Per row, a reorder called `pg_notify` once per member per group, which
Postgres folded at commit. On 2026-11-15, a 100,000-member reorder (the member limit) on a
127-group benchmark took 16 to 27 s with per-row triggers against 4 to 10 s without. The
per-statement trigger takes 118 to 230 ms of that statement (three runs each, load average
46 to 207). A single-row `trials` update stays within 10% of the per-row triggers whether
or not it sets a watched column (1,000 updates, five rounds each).

Columns set only at insert are not watched: `sandbox_graded_in_place`, `retry_of_trial_id`,
`grading_purpose`, `estimated_usd`, a slot's ordinals, an execution's `task_id`; nor is a
job's `output_dir`, written while the job runs (the read keeps run trees of succeeded jobs
only) or by a CLI import whose job joins no group; nor is `harbor_job_config`, whose later
writes are dispatch stamps (`n_concurrent_trials`, the runner image policy key), analysis
and CLI keys, or a local regrade's source, while the read uses only `agents`, `n_attempts`
and a `cas` regrade source; nor a task's identity or `archive_digest` (its one later writer
re-stores the same bytes). A running job's other writes (`started_at`, `wait_reason`,
`external_ref`, placement hold, image fields, errors), a trial's start, an analysis, a grade
projection, a placement decision, a zone stockout and the stored row's digest wake
`run_group:` alone.

The subject follows the `run_group` read rule (`SAME_RULE`), so whoever may read a group
hears its retry state. The Runs row's retry state and the campaign panel's subscribe to it,
one subscription per group, and re-read on the group's facts. Access facts (the asker's
role, a task's visibility, owner, review state, generated-origin mark and shares, a
benchmark's grants, publication, archive and deletion, and each job's owner, whose task
access a Regrade applies) wake nothing: they are checked each time a row reads its
retry state, and again by the server on every action. A row already open can show a stale
answer until its next read: a Retry or Run again the server then refuses, or none where a
new grant allows one. On 2026-11-14 the campaign panel heard `run_group:` under one key for
all of a viewer's groups, so each routine event re-read every group back to back: one
viewer sent 6,219 retry-state reads in 50 minutes, 70% of the API's database time in one
window.

STA-107 deleted both test modules below and, later, their helper modules, so none of
these checks runs now. `test_live_run_group_retry.py` placed each fact the read uses
in one of `RETRY_READ` (with a reason each), `RETRY_FIXED` (no later write can change it,
each naming its writers), `RETRY_CO_WRITTEN` (mapping a column to the watched field its
writer changes with it), `RETRY_ACCESS` or `RETRY_LOADED` (the four tables SQLAlchemy
loads with each job, placed on their `job_id` join column alone, so a value of theirs
that the read uses fails the guard). It holds the head's triggers to
the registry, each per statement with its transition tables, and the downgrade's to
`f0d2dd002eee`'s, and checks that one member reorder wakes each group on the benchmark
once. `test_live_run_group_retry_writes.py` wrote each watched table and column for real
against `RETRY_READ`, so a fact the registry drops fails there, checks that a tile flip
wakes the groups holding its task and no other, and sets each watched column to its own
value to hold that an unchanged value sends nothing.
Its guard, `test_the_retry_read_uses_no_column_without_a_place`, captures every statement
the read sends (with `statement_columns.py`, deleted in STA-107) on a group where each branch runs, and fails on
a table the statements name, or a column they join, filter, order on or return in a
narrower projection, that no list holds; a whole row's columns are held at table level.
It then runs the read again with each loaded row, and each row an eager (`selectin` or
joined) relationship loads with it, deferring its unplaced columns (not listed, not a
primary key, its table not `row`) so that reading one raises, and fails naming the
column; a joined eager load or a refresh that fills one past the deferral fails too.
The guard's group holds one row of each `RETRY_LOADED` table on its slots' jobs, so
that pass has rows to defer. `RETRY_PLACES` merges those lists for it.

Migration `20261105_live_activity_notify` adds one function, `live_activity()`, which sends the
bare subject `activity` used by Settings > Activity's REST fallback (`!fromZero && !zeroPending`;
normal owner reads come from Zero's `activity.*` projections, `zero-display-sync.md`). Its own registry, `ACTIVITY_TABLES`, triggers it on insert and delete
in `job_submissions`, `analyses`, `task_qa_sessions` and `skill2env_generations`, and on an
update of `status` in the first three, the column Activity reads for work in flight. A
skill2env generation's in-flight work is its job's row, so its `stage` wakes nothing.
`test_activity_hears_every_table_it_counts` (deleted in STA-107) compares the installed triggers with
`PLUGIN_USE_SOURCES`, so a later source needs its triggers in its own migration. The 20261103
subject functions are left as they were. Postgres folds repeats in a transaction, so a burst that queues a whole group sends
one notice. `activity` names no row, so the owner check its REST read makes
(`/admin/activity`) is also made at subscribe and revalidated on changed batches or resync.

## API: one stream per tab

A recipient-scoped comparison definition subscription admits only its authenticated
account. The save chooses recipients from the current owner and grants. The stream
does not recheck a grant to deliver the revocation hint. The permission-bearing detail
rereads REST and drops retained benchmark content and controls on a refusal. A viewer
who retains public read access sees the detail with their current permissions.
If the view loses access, a later successful Retry starts without the previous
drafts or confirmations. A transient read failure keeps them.

A trial stream (`routers/trials.py`) holds no authorization cache and has no authorization timer. It
subscribes before its first read to two kinds of notice. Data notices arrive on
`worker_wakes`: `live_relay:<job>:<trial>`, which the worker's event consumer sends on
`ge_worker_queues` in the commit that acknowledges the bucket notification of a relay write
(`infra/gcpbatch/relay_events.tf`, `live_relay.relay_notice`), and `job:<id>`. Authorization hints
arrive on `command_wakes` under a key of the stream's own: it scopes them with `identify` to the
subjects its read right rests on (`trial_stream.trial_stream_subjects`: the viewer, the job and the
retry lineage that can grant it, their run groups and benchmarks and tasks, or a draft and its base
task), so a status change on another job wakes nothing. It authorizes at connect, when a hint or a
LISTEN resync arrives, and before anything it sends after a wait. Before each access check, both
trial streams and the workflow session stream call `reauthenticate_stream`
(`services/api/src/ge_api/services/trial_stream.py`) on the saved request headers (closing on
refusal, user mismatch or `IdentityUnavailable`) and pass the returned principal to access checks,
subject scoping, `_shipped_closing_events` and `_closing_failure`; the local trial stream also
runs that check when its folder disappears after a wait before calling `_shipped_closing_events`
or yielding `failed`. `AUTH_TABLES` also watches
`custom_benchmarks.visibility` and `task_shares.can_edit` (migration `7b2e9c41a5d8`) so a publish
or an editor demotion reaches an open stream. Leaving a billing organization, or being removed
from it, names the account to its open streams too (migration `6d2f8b41c9e5`). While quiet,
`TrialStreamWakes.keepalive` (`services/api/src/ge_api/services/trial_stream.py`) emits only
`: heartbeat` every `HEARTBEAT_SECONDS` (15 s) with no database, storage, sign-in or directory read,
stops on shutdown or `request.is_disconnected()`, and keeps the local watcher's `next_change` future
intact across beats. A stream whose access or credential is revoked while quiet can continue
emitting content-free heartbeats until the next wake checks sign-in and access; no new `step`,
`state` or closing data frame is sent after a wait without a fresh check. With LISTEN down, an idle
stream authorizes once more and
closes (one that sees the loss right after a pass that authorized closes at once), and a new stream
is refused with 503 before any read. Opening a stream loads the job row without its collections
(`raiseload("*")`), because the resolve reads none and each one costs a statement; a model route
adds none. It reads `meta.json` on a thread. A running local job opened by trial id takes at most
six statements from `resolve_trial_stream` to the first `read_steps` for the job's submitter, and no
`meta.json` read runs on the event loop (all in `test_trial_stream_queries.py` (deleted in STA-107):
`test_a_stream_loads_none_of_the_jobs_seven_eager_collections` (deleted in STA-107),
`test_a_model_routed_stream_loads_no_route_rows` (deleted in STA-107),
`test_opening_a_local_stream_reads_meta_json_off_the_event_loop`, deleted in STA-107). Each authorization recheck
loads the row the same way: `may_continue_trial_stream` takes at most five statements for the
submitter (`test_the_authorization_recheck_loads_none_of_the_jobs_collections`, deleted in STA-107). A shared reader
adds one grant lookup to the open and to each recheck. A draft stream is outside both counts: its
open resolves the draft revision, and its recheck calls `get_draft` instead of reloading the job.
The router's `reauthorize` also runs `trial_stream_subjects` on connect and on authorization hints;
this change did not touch those reads. The closing scrubber reloads the row whole because it reads
`credentials` and `gateway_route`. The local-lane stream waits on the native file watcher and
`job:<id>`. The watcher is one flat (`recursive=False`) watch over the trial's live folder
(`.ge-live`, which holds `meta.json` and `steps.jsonl`) and over the run folder's parent, filtered
to the run folder itself (`local_run_folder`). The worker removes the run folder after the ship and
commits nothing after that, and on macOS a watch of the trial folder never reports an ancestor's
removal (issue 2304). Writes elsewhere in the trial folder wake nothing. It asks the watcher for no timeout, and clears its
data notice just before each re-read,
so a `job:<id>` notice landing after the open read is not lost. It closes the watch through awatch's
`stop_event` and waits for it with `asyncio.wait`, so the repeated cancels a closing response sends
never reach the watcher, whose task group would swallow each one and keep watching (issue 1794).
A run folder removed after the stream resolved but before its watch starts fails the watch with
`FileNotFoundError`; `_close_watch` absorbs that, and the stream, finding no meta, closes from the
database (issue 2304).

The API uses the same LISTEN connection for
[Search v2](catalog-search-index.md#publishing-and-refreshing-search-v2).
With automatic builds enabled, a content notice (`search_v2_content_changed`)
or reconnect prompts a check for pending marks or missing digests.
The API ignores `search_v2_index_ready`. A `search_v2_access_changed`
notice wakes streams subscribed to `search_v2` without requesting a build. The open
subject carries no resource ID or digest. Callers must still check permissions
on each page. The [ranked pages](catalog-search-index.md#ranked-search-over-zero)
receive changes through Zero.

`main.py` adds `ge_live_changes` (`_receive_live_change`, delegating to
`live_changes.receive_live_change`) to the existing `TaskShareAuthorizationListener`, and the
listener calls `live_wakes.resync` after a reconnect (notices may have been lost while it was
down). A disconnect also disqualifies streams spanning the gap from proving a complete drain.
`GET /live/stream?s=<subject>...` (`routers/live.py`, OpenAPI operation id
`streamChanges`, since Task QA's stream is `stream`) checks the asked subjects once
through `readable_subjects` and the `LIVE_KINDS` registry, sends `event: ready` with the
subjects it kept, then one `data:` frame per batch of changed subjects. Operator and owner membership
come from that registry, and `refresh_privileged_subjects` reauthenticates the copied request
headers before ready and each changed batch or resync. The same call checks a
`benchmark_groups` or `refinement` subject (`guarded_subjects`) in a changed batch only, since the
subscribe just checked it. The viewer's own notice for the same benchmark waits with it
(`held_with_guarded`), so an owner sent both notices of one save re-reads once, and the
batch's other public subjects go out at once. A model-list write packs the workflow
and owner subjects into one committed PostgreSQL notification. The listener releases the
subjects together, and `held_with_guarded` holds the admitted owner subject with
`refinement` when both are present, so one settings query re-reads once. An owner
watching another workflow only receives the catalog subject. One credential check runs at a time;
additional private wakes coalesce and are checked again before delivery.
The returned account must match the original viewer, and subjects can only be removed from
the initially admitted set. Revoked or expired credentials silently lose all subscriptions;
local dev-header simulation still uses its effective fixture role. A revoked or expired
stream cannot regain subjects; it needs a new connection with fresh credentials.

The trace folder, trace run and refinement subject keys use lowercase UUIDs on the stream.
Direct workflow pages normalize their route UUIDs before subscribing (STA-1728).
The browser compares subject strings exactly, including any round suffix.

This uses the same credential and account policy as a fresh request. The API receives
Authorization or development identity headers; in a build that signs people in, the web
bridge turns a browser's AuthKit session into an Authorization bearer before forwarding.
Since STA-1061 slice 1.13 this repository's own bridge sends only the development
identity, and the AuthKit stream expiry described below belongs to that other build, as
does the OIDC token check since slice 1.17.
API-key authentication may update
its usage timestamp once per five minutes. OIDC verifies JWT signature and expiry with
cached JWKS (five-minute lifetime and bounded discovery), and normal account resolution may
update signed email or recover missing WorkOS profile fields under its five-minute claim
cooldown. The existing OIDC principal query checks the locally recorded WorkOS session
revocation after acquiring the identity locks during bearer reauthentication. Initial
authentication also checks after any WorkOS profile lookup. Private
subscriptions drop when a changed batch or resync reauthenticates a revoked session.
An unavailable signing-key discovery fails ordinary authentication closed. On an already
admitted stream it remains distinct from an invalid credential: private notices wait while
one check retries after failure-only backoff (30 seconds, doubling to at most 120 seconds).
The heartbeat and admitted public notices continue independently of that check. Public
notices on a stream admitted with privileged subjects first check that its account is active;
they do not wait for credential discovery. If initial privileged verification is slow,
the stream can first announce only the public subjects, then announce the verified full set.
Revoked subjects and queued changes leave `LiveWakes` together. Each stream snapshots
changed subjects, resync and shared-timer heartbeat intent separately. A private notice
queued during account lookup may leave a stale wake after revocation, but only explicit
heartbeat intent emits a heartbeat; pending public changes, resync and timer intent survive.
Ordinary public-only streams and heartbeats perform no principal lookup after admission;
a `guarded` change does one lookup for its own delivery.
A route regression disables authentication after admission and verifies public ready,
change and resync frames still arrive. A stream that loses
all subjects stays open for opaque heartbeats. A public resync held back while the account
check ran is dropped when the credential re-check then removes every subject. After a data frame it holds
`BATCH_SECONDS` before the next data frame so a burst of writes is one re-read; heartbeats
remain independent of that one-shot batch wait. A
`resync` frame tells the tab to re-read everything. `LiveWakes` keeps streams by subject and
runs one heartbeat timer per process while any stream is open. A quiet stream sends it as an
`event: heartbeat` frame, which keeps the tunnel from closing an idle stream and is when the
tab retries each query whose last read failed.

## Worker cancellation

Each worker process that serves job activities adds `ge_live_changes` to its own
`TaskShareAuthorizationListener` after schema admission. Startup cleanup closes a
created listener and releases the instance lock. Closing a listener leaves each channel
in turn; a channel whose UNLISTEN is refused is logged as WARNING, and the connection
still closes (terminated if its close fails, or if the cleanup is cancelled, in which case the
cancellation still reaches the caller), so shutdown no longer ends in `worker crashed`. Cleanup in
`_connect()` after a failed or cancelled `add_listener` uses the same guarded close and terminate
fallback so a close error does not mask the cancellation or escape the retry loop. Those close and
UNLISTEN warnings carry the exception type and message, no traceback, so the known Cloud SQL connector
refusal reads differently from any other shutdown failure. `WorkerWakes` routes subjects without the SSE heartbeat. Image composition subscribes to the job and its owner's subjects before
reading cancellation and `User.is_active`, then closes the read session before waiting.
A `job_submissions.cancel_requested_at` commit sends `job:<id>`; migration
`20261105_worker_user_wakes` sends `user:<id>` when `users.is_active` changes.

Each Docker subprocess races completion, that cancellation wait and its deadline.
Cancellation stops the process group during base checks, builds and certification.
Before composition, a listener availability check defers an unstarted build without
charging its launch attempt. Listener loss or worker shutdown during a Docker wait
stops and reaps the subprocess. The worker locks the job and checks committed cancellation
and owner suspension; either cancels the job and leaves the shared spec pending.
Otherwise the charged attempt uses its normal retry budget. An exhausted attempt fails
both the job and its build spec; the original start time is retained. Reconnection
subscribes every channel before enabling retries to read fresh state, including changes
committed while the listener was disconnected.
There is no idle state timer or new reconcile in this path. Other worker waits remain
for later work; Zero's five-second authorization timers were removed on 2026-11-30 (STA-76).

Image composition refuses a git-sourced MCP before any git command when its repo starts with `-` or its subdir is not a canonical relative path, naming the field. It also refuses an env key that is not a shell identifier while resolving the descriptor, so a cache hit carries the same contract (2026-11-30, STA-87).

The same worker listener also subscribes to private `ge_worker_queues` notices.
The CLI listing consumer registers `queue:cli-model-listing` before reading its
durable JSON requests and drains again after reconnect. Its SQL trigger notifies
inserts, deletions and changes to `requested`, including lease claims and results.
The browser listener does not subscribe to this channel. Only an enabled control
worker runs listings; its original writer still checks the credential and secret
before saving. Each batch leases at most one request per principal and waits for
that principal's active leases to end before claiming another. Claimers lock the
principal before taking a fresh eligibility snapshot. Empty queues wait
for a notice, reconnect or shutdown; blocked requests wait for their principal's
latest active lease expiry, and a failed database operation backs off from one second,
doubling with no ceiling (Code rule 12), cut short by a notice. No reconcile row wakes
it (the `cli-listing-asks` row went on 2026-11-17, PR 35a): the next request's own notice
ends a long wait.
The deadline session closes before waiting. Its `FOR UPDATE NOWAIT` turns a locked
ready request into failure backoff. A plain read would repeatedly schedule
zero delay; skipping the row would wait indefinitely after an unchanged unlock,
which emits no notice.

The gateway-sync consumer (`se_key_access.run_gateway_sync`, control workers with a
gateway) registers `queue:gateway-sync` on the same channel. Triggers append a
`gateway_sync_asks` row in each commit that changes what LiteLLM must hold for a saved
key, an SE key or a person's call-record switch (`record_switch`, 2026-11-10), and the
row's insert sends the notice. A pass settles each asked
subject once and deletes only the asks it read, so one committed meanwhile wakes the
next pass; an empty table waits for a notice, reconnect or shutdown, and a failed
subject keeps its asks and backs off from 1 s, doubling with no ceiling (Code rule 12).
Before each first-use hold, the API commits a `saved_key_write` ask for that name and gateway.
The insert wakes the worker. It reads each write separately and keeps a pending ask until
settlement or the database deadline, even if it already blanked a stale name. A failed
cleanup keeps the ask. The worker removes asks for deleted credentials.
When a hold fails, the API commits settlement and a `saved_key` ask together. That insert
wakes the worker to sync the current value even if the name stayed the same.
An edit notice or the shared reconcile can wake the worker again.
An ask's notice does not end that wait, so a signed-in user flipping `PUT /settings/gateway-calls`
cannot drive a management write per flip while LiteLLM fails (the wait was already deaf to asks
before the ceiling went). The single `remote-lane-reconcile` row runs `wake_gateway_sync_asks`
(default every 5 minutes) as an isolated step, sending `queue:gateway-sync-reconcile` while any
ask waits, and that ends it; a consumer with nothing failing wakes on either notice. There is no
other timer. The listing and display consumers, and a registered compute-usage one, still end a failure wait on any
notice, as they did before, which is why the gateway sync wake ends its backoff.

The same wake reaches `run_record_work` on control workers. Removing a deleted trace folder,
[on its date](../adrs/adr-0096-deleted-data-is-removed-on-a-date.md), queues a 2-element
`workflow` row `[owner_id, folder_id]` in `gateway_call_work`, whose insert sends the
notice; ending a workflow run or storing a late batch after its end queues a 3-element `workflow` row `[owner_id, folder_id, run_id]` for
[the run's ATIF save](trace-data.md) (STA-1144). A 4-element one, `[owner_id, folder_id, lane, folder]`,
asks for the files of [one collected run](trace-data.md#refinements-sessions-collected-for-the-admins) to be deleted.
The worker drains these requests on startup and wake (`drain_record_work`), settling
non-save asks first and re-checking for newly queued non-save asks before each run
save (and before returning into failure backoff when a save pass has failures) so a
deletion waits for at most one save without running saves concurrently beside deletions;
failed asks stay queued for the existing failure backoff and shared reconcile (STA-1207,
STA-1144).

A build that delivers usage registers a [Stripe usage consumer](../adrs/adr-0047-stripe-usage-meter-delivery.md)
on the control worker; this repository has none since STA-1061 slice 1.5, and
since slice 1.6 nothing here sends `queue:stripe-usage` either. The existing
`remote-lane-reconcile` step runs the `WorkerRegistration.usage_delivery_recovery`
steps that build registers.

## Browser: one EventSource, many queries

`LiveEventsProvider` (in the `(app)` layout) opens one `EventSource` per tab while any
subscription exists. `useLiveSubjects(subjects, queryKey)` registers a query's subjects and
re-reads that key when one changes, through one gate per key, held only while a re-read runs or
waits: a change that lands during a read waits for it, never aborts it, and causes one read after it (`cancelRefetch: false`). A
heartbeat retries each failed query alone, through a gate for that query, and skips one already
being read. `useLiveReads` does the same for a list of
queries (`useQueries`), one subscription and gate per query, so one query's change re-reads no
other. Falsy subjects subscribe to nothing, which is how a
query waits only while it is queued or running. Subscriptions added in one tick reopen the
stream once. When the new request shares subjects with the last ready set and the
current stream has an id, an ordinary swap sends that id as `retire` on the same GET
unless a dropped stream already requires recovery.
The server requests retirement after subscribing. The new stream delivers
immediately. The old one can still have a batch queued from before the swap, so the
tab listens until its `end`. After `ready`, the tab accepts old frames only for
subjects the replacement admitted. A quiet, completed drain adds no reads for unchanged subjects.
A change heard on both streams can still cause another read.

The Refinements page (STA-1651) listens to `trace_folders:<viewer>` for workflow scope
and `refinement_cards:<viewer>` for saved cards, including the first card of a workflow.
The app targets the workflow's owner and stored share recipients in its internal
notification. Before delivering the card-list subject, the stream reauthenticates the
viewer and checks the affected workflows against the list read's access rule.
The browser receives the account's aggregate subject. Internal candidates wait with
guarded changes during frame batching, identity retry and stream retirement. After a
scope notice or a recovered gap, the page withholds card responses from reads begun
before that revision. It displays cards from the current workflow list after both reads succeed.

The Workflows list (STA-1729) listens for `refinement:<workflow>` while a folder loads
or awaits Retry. The shared batch waits for the stream to answer for the mounted
subjects, up to one second (ADR-0049). A disconnect also releases the read.
Each row records its subject revision and notice count when the read starts.
When the folder allows refinement and the batch answers, the detail key takes over.
A newer revision or a notice during setup triggers a refresh, including admission
after the deadline. The batch covers earlier frames. If a batch fails and the
original readers leave, a configured folder can take over heartbeat recovery.
Opening a workflow or lane requests full records if cached rounds are missing
or the viewer's cached batch started after the cached detail read.

The workflow pages listen for `trace_folder:<workflow>` and the plan page also
listens for `refinement:<workflow>:<round>` (STA-1653). A 401, 403 or 404 hides
the workflow or plan under that viewer's query key until a successful read of
the same key. A late comment reply or a 503 cannot lift the refusal. A failed
refresh with a 503 alone keeps the previous result visible.

A further change opens a replacement even if the current stream has sent
neither an id nor `ready`. In that case the tab cannot request retirement.
At the next `ready` it re-reads the subjects shared with the last ready set
that the new stream still hears. New subjects use the usual catch-up.
A query that needs both gets one read for that `ready` event.

At most two old streams overlap the current one. Each swap keeps its immediate
predecessor and the active drain or earliest remaining listener. The tab remembers
gaps from superseded drains until the next `ready`. If a retirement notice fails,
the old stream can stay open until a later swap, resync, token handover or teardown.
An old stream that fails after `ready` triggers an immediate read of its shared
subjects that the replacement admitted. A drop before `ready` uses the usual
reconnect recovery. Token renewal covers unfinished drains with a recovery read
when the handover finishes.

`readUntil` serves the first pick and the Studio load form.
It has its own deadline and no timer re-read. The first pick and the Studio
load form's progress follow run one read at a time (`oneAtATime`): a change that lands
mid-read asks for one more read after it, so an older reply never lands after a newer one.
`readUntil` can also hand its caller that gate (`onReread`), which the Studio form's
progress sample uses. A callback subscription is also called when the stream first confirms
it hears a subject; `LiveEvents.heardRevision(subject)` is the place of the last frame naming
it or the last recovery (a reconnect or a `resync`) in one sequence of all frames and
recoveries, so a callback that must not act on that first replay compares it with the value it
saw at subscribe (the model picker's credential listings do, T14). While the subject is on
the stream it only rises, and two events in one millisecond still differ; a subject that
leaves the stream, or a closed `LiveEvents`, forgets its frames and starts again. The gap
between two values is not a count of the subject's changes, because frames for other
subjects move the sequence too. `LiveEvents.hearing(subjects)` says whether a change to any of
them would be heard now: the server has confirmed each one, the tab is shown, and the stream has
not dropped since its last ready. The catch-up after a drop runs before it says yes again. The
harness box asks it before it shows a held card (`heldAgentModels`,
[agent roster](../schemas/agent-roster.md)), and keeps `listings:` subscribed for that.

For an AuthKit-backed `GET /live/stream`, the web bridge ends its upstream at the
verified access token's `exp` with one deadline independent of private writes. Twenty
seconds before expiry it sends one `expiring` frame between complete SSE frames. The lead
falls inside AuthKit 4.6.3's 30-second proactive refresh window for short-lived tokens;
live handover time has not been measured. A visible tab opens a replacement through
AuthKit. Drain-capable streams receive a private stream capability. After the replacement
subscribes, it commits a retirement marker on the same PostgreSQL channel as the changes,
scoped to that authenticated account. The old process receives the marker after earlier
committed notices, stops accepting later ones, drains its batches and authorization checks,
and sends `end`. The tab buffers replacement changes until both its `ready` and the old
`end`, then applies them; an unchanged handover makes no recovery read. A change heard on
both streams can still cause another read. If a marker or end is lost, the old stream's
existing expiry or disconnect causes one recovery read, without another timer. A listener
gap prevents that stream from sending an authoritative end. A refused replacement retries
with the normal failure backoff. The same expiry cannot trigger another handover. A hidden
tab lets its stream drop and holds recovery reads until shown.
The bridge rejects a missing, expired or unrepresentable expiry for this stream. API-key,
development-identity, other API requests and other streams retain their existing lifetime.

When the API server begins shutting down (`_GracefulServer.shutdown` in `services/api/src/ge_api/serve.py`),
it sets `app.state.stream_shutdown` before uvicorn waits for active tasks to finish, so open SSE streams
(`/live/stream`, `/trials/{id}/stream`, `/task-qa/sessions/{id}/stream`, and `/task-qa/runtime/{id}/{gen}/events`)
return cleanly and finish their HTTP/1.1 chunked responses instead of blocking until Docker sends `SIGKILL`.
On the web bridge (`web/src/lib/api-transport.ts`), a single `SIGTERM` listener installed while any proxied
response body is open (`closeEventStreamsForShutdown`) cancels active upstream readers and ends their
downstream `ReadableStream`s for every proxied body across the `/api/ge` bridges (JSON, artifact downloads and
streamed responses) and the CLI proxy (`web/src/app/api/cli-proxy`), so Next.js's `server.close()` drains
without `SIGKILL`. `withLiveDeadline` and `withShutdownClose` end SSE bodies cleanly (`controller.close()`)
when an AuthKit expiry deadline fires or the upstream socket terminates while the client is still connected
(client-aborted disconnects still propagate the abort error); `withShutdownClose` errors non-SSE bodies
(`controller.error(...)`) on shutdown, for a body that starts after shutdown began, or on upstream failure,
so a truncated transfer cannot look complete. Clean EOF lets Next.js finish chunked framing
(`res.end()`) instead of destroying the response socket (`res.destroy()`), so Cloudflare closes HTTP/2 streams
with `END_STREAM` rather than `RST_STREAM` (`net::ERR_HTTP2_PROTOCOL_ERROR`) and `EventSource` or
`trial-stream.ts` reconnects cleanly.

A dropped connection is retried by `EventSource` itself. A stream the API refuses (an HTTP
error status) is reopened after 2 s, doubling to at most 30 s with up to 25% jitter, and
the delay starts over once a stream sends `ready`. `web/src/lib/stream-backoff.ts` holds that
delay, and the Task QA transcript stream reuses it, starting over once its source opens. The
same file holds `retryableStatus` (408, 429 and 5xx), which the failed-read rule and the live
trial stream share. A hidden tab keeps its stream open and holds
the subjects its frames name (a `ready` after a drop, or `resync`, holds all of them), and a
subscriber added while hidden holds the change it missed. Showing the tab re-reads those
subscriptions once and retries every other failed query on its own; a hidden tab's
heartbeats retry nothing.
Zero's `hiddenTabDisconnectDelay` is the largest delay `setTimeout` accepts, so a tab hidden after
Zero connects keeps its replica that long too. A tab opened hidden reads REST until it is shown, because
Zero 1.12 connects only to a visible tab. It connects once shown (timings in
`zero-display-sync.md`).

A page reads a row and then subscribes, so a change can land in between. Two rules close
that gap. When a stream sends `ready`, every subscription whose subject that stream newly
hears re-reads once; "hears" means the subjects the `ready` frame lists as kept, so one the
server refused on an earlier stream and accepts now re-reads too. When a subscription joins a stream that already hears its subject, it
re-reads only if a frame for that subject arrived after its query's read began.
A subscription can ask for no catch-up (`catchUp` false on `useLiveSubjects` or
`LiveEvents.add`, including function-callback subscriptions with no `since` such as a
Zero-backed custom benchmark detail's grant listener). A newly ready stream re-reads it only
for a subject an earlier `ready` left out, or when a query read began before subscription,
as a cached read does when a panel reopens. Frames, a drop and `resync` still rerun it;
heartbeat failed-read retries cover query-key subscriptions only.
`RunGroupsTable` asks for this on an expanded row whose Zero row says nothing is running, so the
panel reads its detail, cohort, lineage and retry state once on expand. A change committed
between those reads and the stream's `ready` (the stream took 0.26 to 0.77 s to open on dev,
2026-12-11) waits for that group's next frame. Running replica rows and linked groups shown
off the page keep detail catch-up. A REST-listed row reads detail on expand without
adding detail catch-up. Its other panel reads keep their existing catch-up.

For a visible cold Standard or Model group page after Zero reports complete no-row,
the first REST query stays disabled while its ordinary subscription opens. The
current stream must have requested the exact leaderboard subject. Its ready
frame settles coverage or omission, and failure, hiding or the one-second
deadline also releases the page. During a covering handover the wait ends after
the old end and the buffered invalidations. Ordinary ready, change and recovery
invalidations still run, so a page already reading catches up. The cold Standard
and Model group summaries wait on the benchmark groups subject for custom
benchmarks and the definition subject for datasets. Analyze's model rows
wait on the leaderboard subject. The stored row's first
delivery asks for no second Standard summary; a rebuild committed before that
delivery waits for the next change. Analyze subscribes to the Model rows
with the summary, so one ready can release both. On the Leaderboard tab,
an unnamed Standard page subscribes after the summary answers. In
Standard Analyze, custom benchmarks and datasets request the leaderboard
subject alongside the list after navigation is restored for the current revision
(STA-1353, STA-1433). While Zero checks or supplies a page, a subscription
keeps the subject without asking for the page or its evidence on a frame.
A list or page refusal ends that extra subscription. A REST fallback listens
on its own query key. A visit has one such wait
for its page, and a later group that Analyze opens by itself gets one more
(STA-1352). A manual choice skips the automatic group's stream wait even
when Zero has yet to answer for that group. The usual catch-up still runs if
the page starts before coverage (STA-1304). See
[ADR-0049](../adrs/adr-0049-leaderboard-first-read.md).

Run scores subscribes to `scores` and `user_runs:<viewer>` together while
[Zero](zero-display-sync.md#custom-benchmark-run-scores) opens. The same
wait applies to the first cold REST read. A task's
graded runs do not wait: imports arrive with that read since 2026-12-22 (STA-1077).
`useJudgeCatalog` uses the same one-second wait for `credentials:<viewer>`,
`endpoints:<viewer>` and `platform_models` together before its first `/judges/models`
read, keeping `catchUp: true`. While Zero's judge rows are shown it makes no such read
and keeps no subscription to those subjects (STA-1920 P3).
`useViewerRunGroups` and `useGroupActivity` (`useMembersRefreshOnSettle`) use the same
one-second wait for each cold page's `run_group:<id>` subjects before reading `GET /run-groups`,
keeping `catchUp: true`.

For Run scores, `LiveEvents.whenSubjectsSettle` keeps the first REST read pending while the tab
is visible, the stream has not dropped and either subject still awaits the
current stream, a scheduled replacement or a handover. A ready frame that
omits a subject releases the wait. If a later frame admits it, the ordinary
catch-up repeats the affected read. Both subjects share one deadline.

A direct task-share change can leave a group or trial control visible until its next
read (STA-885). While an observed refresh is pending, the protected actions retire
and retained evidence stays visible. The controls send no workspace prefetch.
Activation re-reads just group detail, the current lineage page or trial detail
after any in-flight read settles. Only a fresh target for the same viewer and scope
can open the workbench. The destination also checks access on its own read,
including when opened directly in a new tab.

The grading replacement status on the trial and workbench follows job events
using the ordinary job subscription prefix. One event re-reads each mounted
response shape once when ordinary and opt-in job details share the page.
The action requires a settled target for the current trial, viewer and
replacement. Activation re-reads only the opt-in detail.


`web/eslint.config.mjs` refuses a `refetchInterval` that is not `false`, any `setInterval`, a
sleep inside a loop, and a refetch inside a loop, outside tests. Three lines carry a reasoned
disable: the API keys page's clock, the grade panel's score animation, and the repo import
page's one-click retry of failed sets.

## Studio load progress

Unsloth Studio has no progress push. `GET /v1/load-progress` is a snapshot that Studio samples
when it is asked (its schema says "sampled on demand", and its route text tells a frontend to stop
polling once `phase` is `ready`). Its 451 routes (OpenAPI recorded 2026-10-04) stream only training,
generation, export and run events, and GE runs no code beside a user's Studio. There is no producer
to subscribe to, so nothing in the API reads Studio's progress on a clock.

A load's start and end reach the page through GE's own writes. `begin_load` sets the endpoint's
`studio_load_expires_at` lease, the load task clears it when the load ends or fails, and the
post-load refresh flips `loaded`. The `model_endpoints`, `endpoint_models` and
`studio_load_jobs` triggers send the owner's `endpoints:` event on committed changes.
The load waiter reads the in-use fact after its existing private notification and wakes
the owner when that fact changes; the page derives the wait text on its next read.

The progress route reads Studio when it is asked and writes nothing. It reads the job and lease
from the database, resolves the target and derives wait text for the current request. When Studio
does not answer, it reports `loading` with no numbers, not a 502 and not zeros. An expired lease
reports an interrupted load; a new request may replace it, but nothing restarts the old request.
A load without a stored job is reported from Studio's own `/v1/load-progress` and `/v1/status`. A stored
sample would fire the trigger, wake the page and ask for another sample, a loop with no timer in
it, which is why the read stores none. The four `studio_load_*` progress columns the follower
filled are dropped (`20261107_drop_studio_progress.py`); the lease column stays watched.

The load form reads the progress route on those events and on a sample: while a load runs and
the document is visible (Page Visibility API), it reads again `PROGRESS_SAMPLE_MS` (2 s) after
each reply. Studio exposes progress only as a snapshot, so this is the one sampling wait
(`polling-allowed: sampling StudioLoadForm`) and it exists only while someone watches a running
load. It stops when the load ends, when the tab is hidden and on unmount, and resumes when the tab
is shown. The sample and the events go through one gate (`readUntil`'s `onReread` and the
follow's `oneAtATime`), a tick is skipped while a read is under way, and a failed read uses the
form's failure backoff (1, 2 and 4 s), not the period. If the load process dies before recording
an outcome, samples can update progress while its lease is active; after the lease expires the
request reads as interrupted. A closed or hidden form learns this on its next read; nothing
restarts the old request.

The load task clears its lease with a failure-only backoff (1 s, doubling) until the write lands
or the lease has lapsed, and stays alive meanwhile, so a second load is refused as before. The
load form retries a failed progress read after 1, 2 and 4 s; that retries a failed request and
never re-reads an unchanged load. When a read the 2 s sample started still fails after those
retries, the API is unreachable (a deploy restart, a network drop), so the form keeps the load
running and samples again, for up to two minutes (about twice a deploy restart); past that, or
for a read a change notice started, it gives up and re-checks the list. The load task's lease-clear
backoff never sleeps past the lease.

## Additional polling identified for conversion

`scripts/polling_guard/common.py` defines shared site identity, runtime input
classification, configuration literal rules and matching for masked delimiters. It
also exposes JavaScript lexical keys, including query intervals whose disabling rules
differ from configuration settings. It does not scan inputs or enforce the polling
rule on its own.

`scripts/polling_guard/javascript.py` sends an explicit batch of JS, JSX, TS, TSX
or Astro sources to one finite worker. The worker returns lexical masks, owners,
bindings, references and executable Astro fragments at original Python offsets.
Comments-only and full-code views serve different configuration readers. Unknown
Astro script types, dynamic attributes and self-closing executable scripts are
manual-review ranges, as are scripts nested in server expressions. Inline type
operands and generic arguments are masked in the runtime view, and shadow checks
use the parser's value-namespace metadata. Explicit .cjs and .cts paths use script
scope; other paths retain module scope. Astro frontmatter and server expressions are
parsed as separate fragments, so references between them require manual review;
the fragment scopes are not a combined Astro module. Parse errors,
missing dependencies and unsupported strict native loading fail visibly; the worker
imports a dependency only from the package's own `node_modules`, never a parent copy. The
package's pinned setup is separate from runtime and does not enable scanning,
classify polling sites or prove that a source has no polling. The pre-push gate and
the tests that read the parser both go through `ensure_parser_installed`
(`scripts/polling_parser_install.py`), which runs setup only when a declared dependency
is missing, has an unreadable manifest or is not at its pinned version, or
`pnpm-lock.yaml` differs from the lockfile pnpm last installed, under a lock on
`setup.sh`; the gate calls it
once before its test lanes, the tests through the `parser_setup` fixture
(`cli/tests/parser_install.py`). The launcher runs
mise's install of `.nvmrc`'s Node when it is on disk, else Node from PATH; setup does the same.
Setup checks and runs pnpm from the parser package so package-manager shims select its pin.

`scripts/polling_guard/javascript_recognition.py` consumes a supplied lexical
analysis and recognizes candidate intervals, direct recursive timeouts, loop waits
and enabled query intervals in each executable fragment. It refuses manual spans
and incomplete fragment facts, and preserves owner and context boundaries. These
bounded patterns can miss dynamic execution and other syntax; no candidates do not
prove polling is absent. It does not scan the repository or enforce a ledger.

This is a scoped inventory of source blocks read at this checkout, not an exhaustive
repository scan. The numbers keep the original group references; the earlier site,
test-sleep and gate-time estimates were not verified and are omitted. This document
change does not report a runtime conversion.

`scripts/polling_guard/bindings.py` provides AST-only Python scope and timing-alias
tracking for a staged guard. It does not scan the repository or report polling sites.
Its bounded lexical hints can miss candidates or report false positives; manual review
is required, and a lack of hints does not prove that polling is absent. Named-expression
results assigned to an outer target and annotated-assignment annotation effects can
execute but are outside the helper's hints and require manual review.

`scripts/polling_guard/python.py` reports syntactic sleep, timed-wait and callback
sites in loops, comprehensions and directly recursive functions, recurring signal
timers, schedule constructors and named configuration writes. Waits are identified by
their enclosing declaration and configuration writes by their setting name. It collects non-docstring strings and static f-string shapes for a later
shell scan. It does not prove a repeated read of application state; dynamic calls,
star-import resolution, helper-mediated recurrence, recursion through nested class bodies
and mixed aliases need manual review. So do loop-carried alias changes, complex loop-else
break paths, unknown module bindings inside compound statements, class-comprehension name
lookup, later bindings in deferred lambdas, timer aliases passed to immediately invoked
lambda parameters, cumulative effects across `except*` handlers, exception-match expression effects,
wrapped module mutations, implicit inline-lambda decorator calls, coroutine consumption,
enclosing-scope alias effects of comprehension assignment expressions,
recurrence in immediately consumed generator bodies, and method recursion with aliased
decorators or fully qualified nested-class calls. The push check and
`--inventory` that compose every scanner are described in `okf/runbooks/pre-push-reviews.md`.

Unknown module unpacking retains conservative bare-name candidates; this pass does
not infer timer values through destructuring.
Annotation hints model the runtime pinned by `.python-version`; Python 3.14+ default-lazy
annotation targets require manual review rather than host-version inference.

Code rule 10 permits one bounded, batched recovery reconcile per application
deployment. Independent scripts and local tools use completion events or explicit
manual checks. A conversion must preserve the owner's cancellation, completion,
authorization and durable evidence rules.

### Original conversion groups

1. `services/api/src/ge_api/services/image_compose.py` races each build child against
   `wait_cancelled` and its deadline. The worker subscribes to job and owner subjects
   before a short-session read of cancellation and suspension, then waits for events.
2. `packages/ge-core/src/ge_core/gcp_batch/runner.py` arms native receipt and runtime
   changes before submission. File events, supervisor exit, Stop and channel failure
   wake the phase; failed subscriptions retry with backoff while exit and group events
   remain live. A launch intent has a one-shot expiry wake, and kernel group sampling
   does not reread receipts on each tick. An exact owned-supervisor reap replaces its
   reusable PID check. It may retire a launcher-owned unclaimed intent only when no
   staged handoff exists and the intent's nonce is the `launch_nonce` of the handle the
   exit proof was read from, never a later re-read, so a relaunch's newer intent is left
   to its own supervisor's claim. Its deadline wakes recovery but retires it only once
   the owner process is gone (`runtime_state` checks the owner first); a handle written
   before that field existed retires nothing at once. Other runtime and intent fences
   still apply. The separate AGY sandbox transport still lacks native notifications.
3. `packages/ge-core/src/ge_core/plugin_session.py` receives idle work and running
   Stop requests through the authenticated runtime command stream; `/next` is a short
   claim/replay after an actionable event. Generation, credential, lifetime and usage
   fences apply across Claude, Codex and Antigravity. Command wire keepalives read no
   database state. Already-running older runtimes retain their two-second calls until
   their current execution ends; browser stream reads remain a separate owner below.
4. `services/api/src/ge_api/services/studio_control.py::_wait_for_endpoint` subscribes
   to a private shared job/route subject and an endpoint-specific model subject before
   reading, then rereads after a committed notice or listener reconnection. Job and
   route writes can wake unrelated endpoint waiters; PostgreSQL folds duplicate
   notices in one transaction. Endpoint-model moves notify both endpoints. The API
   and worker receive these subjects; listener loss prevents waiting while still busy,
   while an idle endpoint can proceed. At the one-shot 900 s deadline, a final read
   catches a release committed before a delayed notice.
   The single timer is that one-shot deadline (guard category `lease-expiry`); a wake
   costs one read and never a timed re-read.
5. `services/api/src/ge_api/services/display_preparation.py` drains the durable queue
   on startup and reconnect, then waits for committed queue changes or the earliest
   retry or lease deadline. A failed database operation backs off from one second,
   doubling with no ceiling, and a failed request's retry delay is `2**attempts`
   seconds. No reconcile row wakes it (the `display-preparation-asks` row went on
   2026-11-17, PR 35a): the next request's own notice ends a long wait.
6. `services/worker/src/ge_worker/service.py` no longer returns a numeric look delay for
   pending runner-image state. A look that only a retry can end returns `HOLD_RETRY` and
   holds its row; image publication waits for its build's release (`AWAIT_RELEASE`).
   The oldest held row of each deployment, image identity and exact pinned digest
   (or unpinned group) gets a stored 30 s deadline; a changed runner policy or
   settled build makes it due at once. Each affected group selects its current head
   under that group's lock, even when an event names only a follower; a hold with a
   cancellation requested cannot be the head. An owned pending registration with a
   retry counts after registered holds, so it can inherit a departing head's deadline.
   A tokenless held row can consume a matching stored ready verdict without a probe,
   except one older than its pinned-image inspection window; within the same identity,
   it keeps its exact run and digest. An authorized pinned head with an active
   inspection window probes.
   The dispatcher delivers that wake without a recurring held-retry row. Cancellation and a lost
   workflow transfer the earlier retry in the departure transaction. An unarmed
   successor inherits any later delivery due; an armed one keeps its own delivery due.
   A preparation failure, successful pin or identity change records an owed handoff in the departure
   transaction and asks for a dispatcher wake. A full pass at startup or on that wake
   drains the asks under each group's lock before due delivery; it arms an unarmed
   head now and leaves an armed head untouched. A busy group or row-locked head keeps
   its asks for a later pass while other groups proceed; a successful release notifies
   the dispatcher in its own commit. The reconcile's wake recovers a lost notice, once
   per reconcile period (300 s by default, never under 60 s).
   Normal cancellation transfers the timer atomically and adds no probe here; after
   a crash the committed ask arms an unarmed successor on a dispatcher pass. A departure
   without an ask relies on startup recovery.
   A NOT_FOUND wake leaves its owner for orphan reconciliation to confirm and release.
   The `held-preparation-retry` handler is removed; a reconcile input that still lists
   its row fails that row's child each time its 30 s period comes due, until a control
   worker's start configures the loop.
   The one numeric image wait left is the 10 s
   `PREPARATION_RETRY_SECONDS` backoff of a launch that met a pending image, batched by the
   dispatcher's due pass. Job status and cancellation reads are also repeated by other
   worker activities. Image-build cancellation waits on subject events. CLI model listing
   drains on committed queue notices and reconnect, with actual lease deadlines and failure
   backoff in place of its former schedule. `PreparationAwaiterWorkflow` stays as the
   durable awaiter that releases runner-image waiters.
7. `packages/ge-core/src/ge_core/live/vm.py` subscribes to native file notifications
   before its initial Harbor snapshot (or waits on a caller-owned `changed` event for
   plugin runs' async pipe readers in `ge_core/live/plugin_role.py`), drains each changed
   transcript and takes a final snapshot at completion. Successful publication waits for
   an event; only failure arms retry backoff. Its preview exclusion is local to
   publication, so runner state watches also work under a configured `.ge-live` parent.
   The raw agent and verifier tails use `Scrubber.straddle` before creating
   steps. They hold a possible prefix of any registered credential, including
   a seat or judge key, behind the committed byte offset. A restart rereads
   those bytes. The verifier handoff flushes held agent text once UTF-8 is
   complete. The final drain also flushes held text.
   The AGY boundary below remains separate.
8. `packages/ge-core/src/ge_core/agy_conversation.py` and
   `packages/ge-core/src/ge_core/agy_mcp_bridge.py` scan mailbox files every 20 ms. A
   Linux Cloud Run gVisor probe showed that host writes do
   not notify inside the current sandbox boundary; the response was readable when
   the 2 s wait expired. The native-watch prototype was reverted. A supported cross-boundary
   event hook is still needed; no filesystem watcher is proven across this boundary.
   Keep the current capability boundary.
9. `packages/ge-core/src/ge_core/adapters/local_runner.py` subscribes to native
   receipt and runtime changes before cancellation and waits for a receipt or its
   six-second deadline. `start_local_supervisors` in
   `services/worker/src/ge_worker/local_supervisors.py` wires `watch_supervisors`
   (retrying a failed `mark_looks` on failure-only backoff) and, on a `host`-queue
   worker, runs `wake_exited_beside` (`adopt_supervisors_at_start`) once at worker start
   across all running local rows with per-row error handling (marking and waking healthy
   exited siblings that have neither `look_at` nor `due_at`, while `retry_beside` retries
   any row whose adoption raised, reusing already-armed live supervisor waiters) to arm
   kernel exit waiters (`pidfd_open` on Linux, `kqueue` `NOTE_EXIT` on macOS, implemented
   in `local_runner_waiters.py`) before the dead-pid check on live supervisors, closing the
   just-opened exit handle when that check raises. uv's CPython has no `os.pidfd_open`, so
   that Linux open goes through libc. Separate
   supervisor and runtime registrations, each fenced by the job's launch epoch (an object
   `clear_job` drops, so a retired job leaves no per-job entry), keep kernel-confirmed
   supervisor exit proof across `_status_sync` even when a runtime waiter arms
   concurrently or an adopted non-child supervisor remains a zombie. When a supervisor
   dies without an exit receipt while its separate Harbor runtime group remains active,
   `LocalSupervisorWaiters.watch_surviving_runtime` (called from `_status_sync` and
   `adopt_or_exited`) waits once off-thread on `_launch_lock` if a staged `runtime.json`
   publication is in flight (adopting a committed record, and removing only the `.tmp`
   stage whose launch nonce the caller observed: the matching launch intent is first renamed
   over that stage, so a crash between the two steps leaves the revoked nonce on disk for
   the next look to finish; a later launch's stage and ambiguous metadata stay blocked),
   sets a one-shot `due_at` for an unclaimed dead-owner
   launch intent, or arms a kernel exit waiter on a live non-zombie group member.
   After that wait, and after a stage recovery that needed no wait, the supervisor-exit
   proof retires only the launch intent carrying the staged nonce observed, because a
   relaunch writes its own intent before its launch epoch exists. When the stage was
   gone or unreadable by the time its nonce was read, neither look uses that proof: the
   waiter only wakes the job, and the no-wait path re-reads runtime liveness without
   that proof and without retiring a launch intent this worker wrote, so a stage that
   committed in between is watched as a live runtime. That path then runs the checks a
   look that saw no stage runs (a remaining stage waits for the next look and a launch
   intent gets its deadline). A look that saw no stage retires only an intent whose nonce
   matches the handle's `launch_nonce` (the launcher and the supervisor both write it),
   never one a relaunch published after that handle.
   In-group members with an unreadable start identity remain armed as wake-hint-only
   subscriptions (no `waitpid`, supervisor-exit proof or retirement authority), proven
   mismatches or lost membership close without permanently consuming the bare PID, and
   `OSError` / `PermissionError` on failed arming or restricted `/proc` propagates for
   failure-retry recovery; a worker without `host` scope keeps no local runner, so the
   shared reconcile's `exited` step runs only in a worker serving both `host` and `control`.
   Because only `ESRCH` (`ProcessLookupError` on `os.killpg`) proves a process group
   `INACTIVE` and the last member's exit event fires while that member is still an unreaped
   zombie, `JobActivities.recover_local` (now folded into `remote-lane-reconcile`) retains
   `JobService.mark_exited_supervisors` until ticket `zombie-fence` provides the post-reap
   event. The legacy `recover_local` and `sweep_batch_status` histories keep
   their old steps, but no registry row starts them. Production serves no local runner
   on its control plane. A row whose runtime is still live under an armed waiter is woken again
   by each `remote-lane-reconcile` run (300 s by default), because the mark sets no `due_at`.
   Existing process-group cleanup, receipt authority and macOS process handling remain.
10. Removed on 2026-11-21 with the Skill2Env conversion: its local runner and runtime
    rechecked child and runtime state every 200 ms, and its vendored generator checked a
    cancellation marker. All three files are deleted, so this site has no poll to replace.
11. `services/api/src/ge_api/services/bundle_stream.py` now waits on an
    `asyncio.Event` that the reader thread sets when queue capacity returns. This group
    is already event-driven at this checkout and is not a pending poll site.
12. `packages/ge-core/src/ge_core/plugin_session.py` rehashes the native transcript
    every 100 ms for up to 2 s after a turn acknowledgement. Replace the repeated digest
    read only when the CLI exposes a persistence or completion signal.
13. `packages/ge-cli-core/src/ge_cli_core/harbor/supervisor.py` waits for child exit in
    100 ms slices and checks process-group existence during its one-shot kill grace
    (`PROCESS_GROUP_GRACE_SECONDS`). The worker runs it through `ge_core.harbor_process`,
    and `se`'s judge rungs run it directly. The supervisor sends each group one stop signal
    and then only the SIGKILL at the end of the grace, because a second signal ends
    Harbor's container teardown early; a Local Docker cancel therefore signals Harbor
    directly only once the supervisor is gone. The job's handle records the supervisor's
    kernel start identity beside its pid, so cancel, status and the exit check do not take
    a reused pid for the supervisor; a handle with no identity, written before it was
    recorded, has the supervisor's group and Harbor both signalled. The ordering between
    forwarded signals and child exit is a durable boundary; pidfd alone does not replace
    full process-group cleanup. The supervisor places the config pipe link (YAML for the
    worker, JSON for `se`) in an owner-only OS temporary directory and removes that
    directory during cleanup. With the standard runner layout, cancellation, phase receipt
    and live publication watches remain clear of the temporary link. The config payload
    stays in the pipe. The control-plane guard's `EH` row scopes the temporary directory to
    the supervisor's `main`.
    `LocalHarborRunner._submit_sync` starts the supervisor with HUP, INT and TERM blocked
    (`hold_forwarded_signals`), and `main()` installs its handlers and unblocks them first,
    before argparse or any I/O, so a cancel sent before then writes the 143 receipt instead
    of killing the supervisor. Harbor itself starts with none of them blocked. A supervisor
    that never reaches `main()` (stuck in interpreter start or import) cannot be stopped by
    TERM; only SIGKILL ends it.
14. `JobWorkflow`, `TaskQaWorkflow` and `PluginRunWorkflow` run their timerless paths
    behind `workflow.deprecate_patch` for `timerless-waits-v1`, `task-qa-timerless-v1` and
    `plugin-run-timerless-v1`; `TaskQaWorkflow` additionally arms a marked `lease-expiry`
    one-shot `wait_condition` deadline at `Seen.expires_at` (`task-qa-credential-expiry-v1/<waits>`,
    re-armed only when `expires_at` moves, with `wake_expiring_sessions_beside` waking live
    expiring sessions once at control-worker startup) for a credential that is never refreshed;
    a sign-in that each launch refreshes (a `SUBSCRIPTION_REFRESH` row) arms none. Both that
    start pass and an import that backfills a held sign-in's expiry (`_backfill_expiry`) mark
    the live sessions with `ge_api.services.task_qa_expiry.mark_expiring_sessions`, which writes a
    fresh `look_at` (`clock_timestamp()`) even over a pending one: a wake that delivered the
    pending look before the import committed read no expiry, and the dispatcher clears a
    look only while it still equals the one delivered. Each mark's
    commit notifies the dispatcher, from `ge credentials import` as from the API, and
    `wake_due` signals each marked session. A secret replace (`replace_credential_secret`)
    marks nothing: it stores `_row_expiry`, which is None for every sign-in a conversation
    can run on that is never refreshed, so it can only clear an expiry, and a deadline armed
    before that clear polls, finds no expiry and keeps the conversation. Since 2026-11-21
    `_row_expiry` also reads `SIGN_IN_EXPIRY`, so replacing a Meta sign-in stores its file's
    `expires_at`; no conversation runs on one, because `CONVERSATION_HARNESSES` holds only
    codex, claude-code and agy. The `_legacy_pause` branches and the
    `job_poll`, `job_prepare` and `job_prepare_once` activity loops were deleted once no open execution
    predated those markers, and the dispatcher's three older patches are deprecated the
    same way. A history recorded before a marker no longer replays. The `deprecate_patch`
    calls go in a later change once no execution carrying them is open. The dispatcher's
    pre-`reconcile-wake-v1` wait (`_until_next_pass`) stays until its live run has
    continued as new.
15. `services/zero/src/launcher.ts` subscribes before its first read of the
    publication's generation and rereads on committed publication notifications and
    listener reconnect, with no periodic publication read. External publication DDL must
    advance that generation and notify in the DDL transaction.
16. `cli/src/ge_cli/_gateway_smoke.py` checks runner status every 1 s and repeats
    cancellation every 250 ms inside a bounded smoke run. Preserve its cancellation
    acknowledgement and timeout result.
17. `scripts/web_dev.py` checks Git HEAD and child status every 2 s and checks `lsof`
    while the dev server runs. Its stop path checks the process group every 50 ms for
    up to 10 s. `mise.toml` starts this wrapper for `mise run web` and forces watchfiles
    polling for the API dev task. `scripts/probe_cli_self_update.py` checks the binary
    every 500 ms during its bounded probe, then waits 2 s before comparing it.

### Other tracked owners

- `services/api/src/ge_api/services/task_qa_wakes.py` has no timer. The Task QA transcript
  stream (`routers/task_qa_sessions.py`) wakes on `ge_task_qa_events` notices and on the
  `ge_task_qa_commands` authorization hints the runtime stream already uses
  (`okf/architectures/task-qa.md`), so a revoked viewer loses a quiet stream when the hint
  commits, not on a clock. Its 15 s comment frame reads nothing, and a LISTEN drop makes it
  recheck once and end; the browser reopens it from its cursor. A LISTEN connection that stays
  open but stops delivering is caught by the listener itself: every 30 s
  `TaskShareAuthorizationListener._supervise` sends `SELECT 1`, and a connection that does not
  answer within 5 s is terminated, so the disconnect hooks run and the reconnect resyncs every
  consumer. Since 2026-11-14 that includes `SiteCountsPublisher.resync`, which runs one site
  counts, benchmark cards and benchmark facet pairs, counts, summaries, and viewer-only counts pass (`rebuild_benchmark_facets`) because a `site_counts` notice sent meanwhile is lost. That probe is a marked lease-expiry keepalive and reads no application state.
  `LiveWakes._wake_on_timer` stays as a lease-expiry keepalive that sets heartbeat intent and
  reads no application state, and `stream_changes`' identity retry (failure-only backoff) and
  both streams' one-second batch hold are marked allowed waits.
- `services/worker/src/ge_worker/schedules.py` is the shared bounded reconcile that Code
  rule 10 allows. The one `reconcile.<deployment>` workflow, `ReconcileWorkflow`, is the
  one recurring timer: its tick is its shortest row's period (300 s by default), and it
  starts the registry rows whose periods it crossed as `HousekeepingWorkflow` children
  without awaiting them. The registry has one unconditional row and no settings-gated row.
  `remote-lane-reconcile` is unconditional (default every 300 s) and runs `gateway-sync-asks`
  via `wake_gateway_sync_asks` first, followed sequentially by the `identity_recovery` steps
  a build that signs people in registers (`workos_deletions` and `workos_revocations`; this
  repository has none since STA-1061 slice 1.15), `local-recovery`,
  `image-build-progress` via `recover_image_build_progress`,
  `campaign-reconcile` via `reconcile_campaigns_residual` (one read-only 7-arm `EXISTS` check
  when idle across live/unpublished campaigns, stale cells, deleted-trial/lost carries, missing
  verdicts, and overdue starts/claims past 15 minutes as an expiry fallback if
  `campaign_expiries` lost `LISTEN`), `orphans` via `reconcile_orphans` (one read when idle),
  `usage_close` via `close_usage_attempts` (returns `0` immediately when `usage_close_enabled`
  is false, else one indexed read of pending terminal jobs with zero commits when idle),
  `closed_accounts` via `date_closed_accounts` (one delete that finds nothing and two reads when
  idle), `data_removals` via `wake_data_removals` (returns `0` immediately when
  `sends_to_refinement` is false, else one read when idle), `kept_workflows` via
  `remove_kept_workflows` (one read when idle), remote provider scans,
  `review_runners` via `relaunch_review_runners` (returns `0` immediately when review-runner
  settings are unset), and
  `human-review-repair` via `prepare_human_reviews` as isolated steps so tenant-amplifiable
  local recovery or review storage I/O cannot delay revocation wakes; at
  `reconcile_interval_seconds=0` it still runs those local recovery and
  repair steps every 300 s while skipping remote provider scans. Human review uses the
  same sweep to seed reviewed owners, transfer captured requests and rank outstanding
  work alongside the full selector. Direct job events bypass transfer. Both paths
  commit an attempt token before preparation and credit only observed recipients
  after checking current job routes. A conflict leaves work for the next finish or
  reconcile. Private recovery writes add no Zero event or timer.
  Control workers also run one
  full `reconcile_campaigns` and harness release sync pass asynchronously
  at startup (with failure-only backoff), start a registration's `identity_startup` passes
  beside them, and supervise its
  `invitation_expiries` (STA-1057), which a build sets to delete expired
  `people_invitations` at their stored `expires_at`; this repository registers none since
  STA-1061 slice 1.12.
  `plugin-trigger-renew` moved to `ge_worker.plugin_triggers.trigger_renewals`, which runs one loop
  per plugin: it wakes at that plugin's stored `renew-at` deadline (`RENEW_AT_KEY`) or on its own
  `QUEUE_CHANNEL` subject (`trigger_renew_subject`). The 10 s
  `batch-status-sweep` row was removed on 2026-11-27. Before this
  change, a settings revoke canceled queued plugin rows but asked for a dispatcher pass only
  when it marked a live Task QA chat. It marks local launched plugin runs before cancelling
  them, and now it asks after commit even with no chat mark. Before this change, probe
  rejection marked only local chats and asked for a pass only when one was marked, and it
  stopped no plugin run; now it cancels queued plugin rows and asks after its independent
  commit even with no chat. It commits the revocation and the chat marks first,
  then marks and cancels, in a second transaction that cannot undo them, the queued runs no
  other transaction holds (`FOR NO KEY UPDATE SKIP LOCKED`). A held run stays queued: an
  unlaunched one is refused at launch, and a launched one waits for its owner's reconcile.
  Neither cancel is limited to the writer's deployment, but a writer marks only its own
  rows. A run cancelled on another deployment gets its `look_at` from the status trigger,
  and the same commit notifies that deployment's dispatcher, whose pass wakes it. Before this
  change a deployment's 10 s row found the chats and inactive people another stack's write
  had ended; now `remote-lane-reconcile` runs local recovery (marking and waking its own
  revoked plugin runs and Task QA chats) as an isolated step before live remote-lane scans,
  so a provider scan that is failing or disabled holds none of this back. The row runs
  every `reconcile_interval_seconds`
  (300 s by default and when set to 0, never under 60 s). Another deployment's chats, held
  launched runs and access lost with no write that marks or cancels the row wait up to that
  long, plus the run's own time; a run still open at a tick is not started again until it
  ends, within its activity's 30-minute limit and heartbeat timeout. The legacy
  `recover_local`, `sweep_batch_status`, `reconcile_relay_lapses`, `reconcile_orphans`,
  `relaunch_review_runners` and `close_usage_attempts` sweep
  entry points remain callable for histories already open at deploy.
  Analysis and custom-benchmark delete routes wake every exact workflow concurrently after
  commit; `remote-lane-reconcile`'s local-recovery step signals a deleted row's still-open
  workflow when that wake failed and wakes held group heads, so both wait for its next run.
  `JobDispatcherWorkflow` holds no timer: it waits for a `wake` signal or its earliest
  stored `look_at`/`due_at`. The commit that gives it work notifies `queue:dispatcher:` on
  `ge_worker_queues` (temporal-orchestration.md, Waking and timers), and the loop's own
  signal, once per reconcile period (300 s by default), recovers a lost notice
  (`wake_dispatcher` starts a dispatcher that is gone).
- WorkOS identity sync no longer has a standalone schedule row or timer (the `identity-sync`
  compose service was deleted earlier and the `workos-identity` row was retired in STA-577).
  Since STA-1061 slice 1.15 this repository has no part of it. A build that signs people
  in receives the provider's events itself and registers three things with the control
  worker: a startup pass (`identity_startup`), recovery steps in `remote-lane-reconcile`
  (`identity_recovery`) and a consumer that deletes expired invitations
  (`invitation_expiries`).
  The CLI follow-up service runs `scripts/cli-run-followup.sh` when started explicitly
  to find publication candidates and retained runs; it has no timer. A publication that
  reaches cleanup starts `DatasetCliRunFollowupWorkflow` as a detached child
  (`dataset_workflow.py`), and that child's `dataset_cli_run_followup` activity runs the
  same script with a unique per-attempt `GE_CLI_RUN_FOLLOWUP_REPORT_PATH` under
  `GE_CLI_RUN_FOLLOWUP_REPORT_DIR` (or `/mnt/HDD14TB/datasets/reports/cli-run-followup`
  when unset or empty). When `GE_CLI_RUN_FOLLOWUP_REPORT_PATH` is non-empty, the script
  writes to that path and updates `latest.json` beside it only if the file exists; when
  unset or empty, it falls back to a UTC-timestamped file in `REPORT_DIR`. A missing checkout root, a script that cannot
  start, a non-zero exit and a 2 h local subprocess timeout (which kills the script's
  process group before failing, strictly below the 2 h 5 m activity timeout) each fail
  once without retrying. Subprocess output is discarded (`DEVNULL`); non-zero exit and
  timeout errors name the per-run report path when written, say no report was written at
  that path otherwise, or report the path as unavailable on `OSError`. A worker shutdown or heartbeat loss retries the pass, and a release waits
  while the child is open. The child id is fixed and may be reused, so a
  publication that finishes while one is open signals it to run another pass, and a
  publication that finishes after it closed starts it again. The activity finds the script
  through the worker's
  checkout, so it runs only on the dataset host's checkout. A start or a run that fails
  leaves the completed publication succeeded.
  On the dataset build host, before updating the checkout that held the old timer,
  retire its installed user unit and retain the one-shot service:

  ```bash
  if timer_state="$(systemctl --user show -p ActiveState --value ge-cli-run-followup.timer)" && \
    { case "$timer_state" in active|activating|reloading) systemctl --user stop ge-cli-run-followup.timer ;; *) true ;; esac; } && \
    timer_load="$(systemctl --user show -p LoadState --value ge-cli-run-followup.timer)" && \
    { [ "$timer_load" = not-found ] || systemctl --user disable --now ge-cli-run-followup.timer; } && \
    service_load="$(systemctl --user show -p LoadState --value ge-cli-run-followup.service)" && \
    { [ "$service_load" = not-found ] || systemctl --user stop ge-cli-run-followup.service; }; then
    units="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    { [ ! -L "$units/ge-cli-run-followup.timer" ] || rm "$units/ge-cli-run-followup.timer"; } && \
      { [ ! -L "$units/timers.target.wants/ge-cli-run-followup.timer" ] || rm "$units/timers.target.wants/ge-cli-run-followup.timer"; } && \
      systemctl --user daemon-reload && \
      systemctl --user link "$HOME/Projects/general-environments/infra/systemd/user/ge-cli-run-followup.service"
  else
    printf '%s\n' 'Timer or service lookup, stop or disable failed; leave the checkout unchanged.' >&2
    false
  fi
  ```

  Update the checkout only after this block succeeds; a manual start can still race the
  update. Stopping the service interrupts an in-flight run. The next explicit run finds
  unimported datasets again, but a partial import suppresses automatic rediscovery of that
  dataset; finish it with `cli-runs --dataset`. Run the follow-up explicitly with
  `systemctl --user start ge-cli-run-followup.service`.
- Stripe's deliveries have no route in this repository since STA-1061 slice 1.5; a build
  that takes payments receives them ([ADR-0045](../adrs/adr-0045-stripe-prepaid-checkout.md)).
- Deploy's [sandbox-base job](../runbooks/main-vm.md#sandbox-host-image-bakes) submits
  a Cloud Run update without waiting for completion. Later eligible Deploy runs use
  the job snapshot and, when needed, fetch an execution once per planning or dispatch
  step. A lost conditional write retries against a changed GCS generation.
- On beast, `.github/workflows/release-healer.yml` runs `infra/beast/arm-release-healer.sh`
  for the [workflow completions in ADR-0028](../adrs/adr-0028-deploys-ship-on-a-release.md).
  Each arm replaces pending `ge-release-healer-deadline-*.timer` units with a newly
  named one-shot timer. After `20m5s` it requests a start of `ge-release-healer.service`,
  which runs `scripts/release_healer.py`. Operators can also start the service directly.
- `services/orchestrator/src/ge_orchestrator/runner_build_executor.py` subscribes before
  its authoritative Cloud Build snapshot, then waits for provider events for completion
  and uncertain-submit adoption. Durable GCS intents retain the duplicate-build fence.
  Reconnects and coalesced hints on a separate worker recovery subscription resnapshot
  active owners. Its `_call` heartbeat wait reads no application state.
- Zero sets neither authorization interval since 2026-11-30 (STA-76): `zeroEnvironment` in
  `services/zero/src/config.ts` leaves revalidation and query retransformation at zero-cache's
  own 300 s default, and the 5 s overrides went with the permission endpoint they asked. A change
  to an account's own stored permission list reaches its open tabs as an event (2026-11-29,
  STA-71): the tab holds one Zero view of its own `permissions_generation` and mints a fresh
  token when that passes its token's, which makes zero-cache re-run its queries. That is a
  wait on a replicated row, with no timer, and it needs the tab's cooperation: a tab that
  gives none keeps what its list gave it until the 300 s re-transform or its token's
  five-minute expiry. The server-side invalidation hook that would close that window
  (`services/zero/proof/auth-events.ts`) is not built. No
  Analyze-board rebuild waits on a Zero timer (2026-11-14): a board's `["stale"]` mark, or a
  dirty `LeaderboardModelSettings` row for a setup-only owner, is the durable demand, written
  in the change's own commit, and only that write asks (2026-11-16). The shared recovery
  has no timer: a failed start arms its process's one retry of the start pass on a
  failure-only backoff (`retry_beside`), and a start lost with its process is made by the next process's
  start pass (`ask_owed_rebuilds`), so no read asks. The
  worker's 5-minute `analyze-rebuild-ask` row did that from 2026-11-14 to 2026-11-16.
  A public listing's refresh is asked in the same way (2026-11-17), as the owner kind
  `listing` keyed by its benchmark. The asks are a commit that asks a listed benchmark's
  pass, the start of each of that benchmark's passes, the stamp that stores its setup's
  board, and a change to its name or labels. A lost start of a listing behind its setup is
  recovered by the start pass, which reads each listing whose setup was stamped built after
  its last refresh began; a lost start of a name or label ask waits for the next of these.
  A stamp that leaves no mark skips the listing's gap.
  `web/src/lib/zero-reads.tsx` renews its sync credential after 4 min, retries failed or
  revoked connections after 30 s and skewed ones after 30 s, then 60, doubling up to the
  longest delay a timer takes (back to 30 once a client runs a whole refresh unskewed), and gives each token mint Zero's own 10 s connect
  deadline. `web/src/lib/zero-connection.ts` gives each read that waits for the replica one more one-shot deadline,
  `ZERO_WAIT_DEADLINE_MS` (3 s, 2026-11-16, after a connected replica held the Runs page on "loading…" for 14 s): `useZeroSlow` arms it while
  the read is pending, and rows, a new read id or an unmount clear it. When it passes, REST answers once, and the replica's rows replace REST's
  when they arrive. Those are credential renewal, failure backoff, one-shot deadline and recovery waits; classify them by expiry and retry behavior, not as blind
  reads of unchanged application state.
- Since 2026-12-17 (STA-1058), bucket notifications wake the main and Zero release agents.
  Each agent reads at startup and after a batch arrives on its filtered Pub/Sub subscription.
  An empty pull or its 120 s timeout starts another held pull without rereading the bucket.
  Other pull failures and unfinished passes retry after 30 s. Deploy waits for a matching
  generation or attempt on the VM's report subscription. Hand releases skip that wait.
  [ADR-0011 decision 7](../adrs/adr-0011-main-vm-hosting.md) covers restart, lock and report
  recovery. See [Zero operations](../../infra/zero/README.md) for the retry conditions.
  During a main VM swap, `infra/main-vm/ge-release.sh` follows the new container's log
  and checks its listener once with `ss` before stopping the old container. The final HTTP
  check waits for ready lines only with multiple containers. A failed check retries after
  2 s if the health deadline has not passed (`GE_HEALTH_TIMEOUT_SECONDS`, 120 s).
  `infra/zero/ge-zero-release.sh` waits for Docker's start event if the slot is down.
  If the first `/keepalive` fails, it follows the log from the slot's start and requires
  a successful second read after `zero-dispatcher listening`. The event and log waits
  share `GE_ZERO_READY_SECONDS` (600 s). Each HTTP read has its own 5 s deadline.
- `infra/temporal/config.yaml` sets Temporal's `dynamicConfigClient.pollInterval` to
  60 s, and `infra/temporal/provision.sh` installs that configuration. The provisioner
  also retries port and cluster-health checks every 2 s during one startup. Harbor's
  `packages/ge-core/src/ge_core/harbor/source_network.py` checks proxy ports every
  100 ms for at most 10 s. These dependency and startup checks remain tracked under
  rule 10; their separate owner does not exempt them from conversion.
- Before creating a VM, `scripts/bake_batch_boot_image.py` creates a pull subscription
  on `ge-batch-bake-events` for that bake. The Logging sink in `infra/gcpbatch/bake_events.tf`
  routes guest shutdowns and completed stop calls for `ge-bake-` instances. The script
  waits up to an hour for an event matching the instance ID and zone. Separate subscriptions
  let each bake acknowledge unrelated messages without consuming another bake's event.
  A timeout or broken stream leaves the VM for inspection. The script attempts to delete
  the subscription even on failure or with `--keep-vm`.
- `packages/ge-core/src/ge_core/runner_bootstrap.py`
  installs checksum-pinned wheels and has no recurring wait loop.
- `mise run main-vm:logs` runs `scripts/prod_logs.py`. It reads history at startup, then
  waits on both pipes of `gcloud alpha logging tail`. After the first batch commits,
  even if it contained only duplicates, one history read uses the same overlap as
  replay through the time of that read. The tail stays open during the read.
  Each history command has a 240-second deadline. A timeout closes any active
  tail and follows the failed-read path. The tail itself has no deadline.
  A line received between history and an idle subscription can wait indefinitely
  for a delivery, suppression warning, exit or restart. There is no readiness signal.
  When new entries in one subscription span five minutes of receive time, the
  collector commits the batch and reaps the child. It replays history before
  resubscribing, just as it does on suppression or stream exit. Only failures delay retries.
  The history cursor stays in place while the tail runs. Replay
  starts two minutes before that position or at the initial lookback floor, whichever
  is later. It skips saved insert IDs even when newer entries reached stdout before
  the warning reached stderr.
- `scripts/watch_pr.py` polls GitHub every 150 s by
  default; `scripts/watch_pr_hook.py` and `.codex/hooks.json` can rearm it. Authenticated
  GitHub events must replace it before automatic PR monitoring resumes.
- `packages/ge-core/src/ge_core/benchmark_agents/apex_terminal.py` signals a second
  `tmux wait-for` token, named from the action's status name, after every
  duration-bounded command. The first token serves the foreground wait, whose client can
  outlive its expired duration and then eats that signal, so the final wait cannot reuse
  it. The final-step wait blocks on each pending action's own token under the tool
  deadline and reads the finished statuses once, replacing the 100 ms reread. A timed-out
  final wait leaves its client registered, so the caller abandons the terminal. A lost
  tmux server during that wait fails at once with `ApexTerminalError`, as in `execute`
  and `snapshot`, instead of waiting out the deadline. A lone wait client exits 0 when
  its server dies, so the wait also raises that error when the final status read leaves
  any action unfinished. `poll_running_actions` reads each pending status once per agent
  step, and `_cleanup_copied` re-awaits one cleanup task against a single 10 s deadline;
  neither repeats a read on a timer.
- The standalone `mcp_stdio.py` helper used by EnterpriseOps, Archipelago and Atlas
  sends a one-byte startup outcome through an inherited POSIX pipe after publishing
  status; the starter waits on the pipe or its deadline and reads the receipt once.
  EOF reports startup failure, and a lost starter closes the helper's ready socket.
  The private status file remains the ownership and cleanup receipt. If the starting
  helper is absent or its identity-matched pidfd signals exit, cleanup uses recorded
  server identities to fence signals; a live mismatched helper identity is refused.
  Stopping a helper that is still starting waits on that pidfd for up to 2 s and reads
  the receipt once; a `stopped` receipt or an exit lets cleanup go on, and a live helper
  with neither is refused. The 0.5 s pause between TERM and KILL is a one-shot grace.

### Test polling families

The local-runner terminal helper shared by the runner, shim boundary and worker boundary
tests waits for `on_supervisor_exit`, adopting restarted jobs and honoring each launch
intent deadline once before rechecking status. The local runner's cancel-race case awaits
`on_supervisor_exit` under a one-shot deadline before its one status read.
Several concurrency tests also loop over an existing
event and task state, including `services/api/tests/test_harbor_dataset_import.py`;
plugin workflow tests inspect a fake's call list in a loop. PostgreSQL lock helpers still
query `pg_stat_activity` every 10 ms. A `before_cursor_execute` hook only shows that a
statement reached the cursor; it does not prove lock contention. Keep
an actual PostgreSQL lock-wait observation such as `wait_event_type = 'Lock'` as the
contention proof.

The list records source owners and removal gates, not test or runtime totals. Rule 11 in
`CLAUDE.md` defines the permitted waits for failure backoff, leases and heartbeats,
one-shot deadlines and expiry, after-event batching and safety sampling.
one-shot deadlines and expiry, after-event batching and safety sampling. Inventory taken
at SE `origin/main` 409cd8376 (2026-11-05). Parked by Dave; no PRs, no code.

## Documentation changes

Documentation tables notify the shared `docs` reader subject after a publication
or public contribution commits. Private draft writes notify `docs_drafts`, admitted
only for Admin and Dev operators, with event-driven revalidation for open subscriptions.
Comment events follow their stored, immutable
audience, so publication does not expose a draft-created thread. Both subjects reuse
the tab's existing SSE stream. The page API is now available; the reader is a later layer.
