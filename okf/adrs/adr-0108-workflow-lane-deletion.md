---
type: adr
title: "ADR-0108: Owner workflow lane deletion removes app data at once and stops service state"
description: "An owner can delete one lane of a workflow through DELETE /workflows/{workflow_id}/lanes?lane=<name>. App runs, lane config and per-run trace cleanup go at once; refinement service stop and removal follow through a scoped data_removals row with in-flight guards."
resource: "services/api/src/ge_api/services/traces.py"
tags:
  - adr
  - refinement
  - workflows
  - traces
status: stable
timestamp: "2026-12-28"
sources:
  - "services/api/migrations/versions/20261228_data_removals_lane.py"
  - "services/api/src/ge_api/db/tables/data_removals.py"
  - "services/api/src/ge_api/services/data_removals.py"
  - "services/api/src/ge_api/services/traces.py"
  - "services/api/src/ge_api/routers/workflows.py"
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/services/workflow_repositories.py"
  - "services/api/src/ge_api/services/workflow_databases.py"
  - "services/api/src/ge_api/services/refinement_credentials.py"
  - "services/worker/src/ge_worker/data_removals.py"
  - "services/worker/src/ge_worker/run_end_events.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0092-refinement-job-admission.md"
  - "okf/adrs/adr-0093-workflow-run-ended-event.md"
  - "okf/adrs/adr-0096-deleted-data-is-removed-on-a-date.md"
  - "okf/adrs/adr-0099-refinement-sessions-kept-for-the-admins.md"
  - "okf/adrs/adr-0101-workflow-lane-reads.md"
  - "okf/adrs/adr-0110-staged-loop-settings.md"
  - "okf/architectures/trace-data.md"
  - "okf/runbooks/refinement-service.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1755"
---

# ADR-0108: Owner workflow lane deletion removes app data at once and stops service state

## Status

Accepted on 2026-12-28 for [STA-1755](https://linear.app/standard-environments/issue/STA-1755).

## Context

Deleting a whole workflow removes all its lanes after 30 days ([ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md)),
but owners had no way to remove a single test or retired lane without deleting the entire workflow.
Lanes have no entity table or UUID ([ADR-0101](adr-0101-workflow-lane-reads.md)), and lane names
can be reused after deletion.

## Decision

1. **Immediate app deletion (`DELETE /workflows/{workflow_id}/lanes?lane=<name>`).**
   Authorized with `CurrentUser` for the workflow owner alone (non-owners, shared readers and
   `keeps_refinement` receive `404`; invalid `clean_lane` names receive `422`). When refinement
   is configured, the route reads the service workflow document (with no DB connection held) to
   check whether the lane exists there and collect affected hosted round IDs. In one transaction,
   `delete_workflow_lane` locks the owned `trace_folders` row with `FOR NO KEY UPDATE`
   (serializing with `FOR SHARE` in `start_run`/`_make_place`/`refinement_jobs._check_owned`
   and `FOR UPDATE` in `delete_trace_folder` while staying deadlock-free with `end_run` and
   `run_save`),
   locks and deletes matching `trace_runs` ordered by `run_id` (`FOR UPDATE`), queues one 4-element
   `GatewayCallWork(kind='workflow', subject=[files_owner, workflow_id, lane, folder])` per deleted
   run for GCS cleanup, deletes lane `workflow_lane_repositories`, deletes lane `workflow_databases`
   and discards their vault secrets, deletes lane `refinement_credential_choices` (`eval_id IS NULL`)
   and lane `workflow_staged_settings` ([ADR-0110](adr-0110-staged-loop-settings.md)),
   nulls `refinement_rounds.workflow_id` for `(workflow_id, lane)`, emits `trace_run:<run_id>` /
   `trace_session:<session_id>` for deleted runs, and emits `notify_trace_folder`.
   `_ensure_run` checks pending `GatewayCallWork` rows so a recreated run takes a fresh `run_id`
   storage prefix rather than colliding with queued deletion. Uploaded `trace_groups`,
   workflow-level config (`lane = ''`), eval credential choices, and admin-collected sessions
   (`keeps_refinement`, [ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md)) stay intact.
2. **Scoped `data_removals` rows.** `data_removals` gains `scope` (`account`, `workflow`, `lane`)
   and nullable `lane`, checked by `ck_data_removals_scope_shape`, with three partial unique
   indexes (`uq_data_removals_account`, `uq_data_removals_workflow`, and
   `uq_data_removals_open_lane` where `scope = 'lane' AND removed_at IS NULL`). When
   `refinement_service_url` is set and the lane existed in the app or refinement service,
   `delete_workflow_lane` inserts a `scope = 'lane'` row with `remove_at = now()` and emits
   `notify_refinement` including the affected hosted round IDs. Nonexistent lanes enqueue no
   `data_removals` row (returning `503` if the service cannot be reached to verify a zero-run lane).
   Migration `f4c82d1a9b37` refuses downgrade while any open lane removal exists.
3. **Worker stop, 1-hour `LAST_TOKEN` wait, and scrub.** `DataRemovals` sends
   `{"type": "lane", "owner", "workflow", "lane"}` to `/removals/stop` and `/removals/remove`.
   On `stopped_at` it emits `notify_refinement`; after `LAST_TOKEN` (1 hour) and `removed_at`,
   it clears `next_attempt_at` on unsent run-ended events for that lane, scrubs `lane = None`,
   emits `notify_refinement`, and wakes `queue:run-end-events`. `kept_workflows`, `remove_now`,
   `date_closed_accounts` and `remove_kept_workflows` scope explicitly by `scope` so lane rows
   never affect 30-day workflow retention.
4. **In-flight guards during the cleanup window.** While an open lane removal exists
   (`scope = 'lane' AND removed_at IS NULL`), refinement workflow/card/custom reads hide that lane
   (including master rounds sourcing it, subtracting removed lane `open` from workflow `open`
   only for enabled lanes where `on` is true, and subtracting dropped runs even when no lane
   summary entry is present), lane-scoped `settings?lane=<name>` and round reads (`rounds/{id}`,
   `pull-request`, `patch`, `eval-form`) return `404`, lane-targeting presses, workflow-wide `/master` and
   `/replan` presses, round-scoped writes (`revise`, `plan`,
   `approve`, `send`, `comments`, `build/retry`, `pull-request/retry`, `evals`), and lane
   repository/database/credential/staged-setting writes return `409`, `admit_job` and `job_eval_inputs` refuse lane-targeting and
   lane-less Master jobs with `409 lane_deleting`, and `RunEndEvents` /
   `wake_due_run_end_events` hold that lane's events until `removed_at` lands.

   `refinement-logs` returns `404` for an explicit deleting lane and for a round
   that targets or draws from that lane. The round metadata check runs when the
   workflow has an open removal, as for `patch`. For `request_id` the refinement
   service resolves the subject within the workflow. The app has no exact request
   lookup for its lane and applies no lane-removal guard to that selector.

## Alternatives considered

- **30-day lane retention.** Lanes have no UUID or entity table; keeping soft-deleted runs for 30
  days would require tombstoning `trace_runs` and filtering every run query.
- **Deleting admin-collected sessions on single-lane delete.** Master rounds carry `lane = ''` in
  `refinement_rounds`, so collected master runs cannot be mapped back to a single lane; keeping
  collected sessions tied to whole-workflow deletion preserves [ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md).

## Consequences

- Deleting a lane removes its app runs and hides it from refinement pages immediately.
- Reusing the same lane name for refinement presses or settings returns `409` until the service
  finishes `/removals/remove` after `LAST_TOKEN` (1 hour); new run-ended events for a recreated
  lane wait and deliver once `removed_at` lands.
- Pull requests, branches, and billing records stay intact.
