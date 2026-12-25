---
type: adr
title: "ADR-0099: The sessions of refinement jobs are collected for the admins"
description: "While an admin has collecting on, the sessions that agents run in anybody's refinement and eval jobs are kept in a place that belongs to nobody. Only admins read it, in a section of their own. Nothing in it is refined, and each run is deleted with the workflow it is of."
resource: "services/api/src/ge_api/services/refinement_collected.py"
tags:
  - adr
  - refinement
  - workflows
  - authorization
status: stable
timestamp: "2026-12-25"
sources:
  - "services/api/src/ge_api/services/refinement_collected.py"
  - "services/api/src/ge_api/services/trace_ingest.py"
  - "services/api/src/ge_api/services/traces.py"
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/routers/internal_refinement.py"
  - "services/api/src/ge_api/routers/refinement_sessions.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "services/api/src/ge_api/db/tables/data_removals.py"
  - "services/api/migrations/versions/20261224_refinement_sessions_kept.py"
  - "services/api/migrations/versions/20261225_refinement_collection.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
  - "services/worker/src/ge_worker/data_removals.py"
  - "web/src/components/refinement-sessions.tsx"
  - "web/src/app/(app)/settings/plugins.tsx"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0092-refinement-job-admission.md"
  - "okf/adrs/adr-0096-deleted-data-is-removed-on-a-date.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1241"
---

# ADR-0099: The sessions of refinement jobs are collected for the admins

## Status

Accepted on 2026-12-24, as part of
[STA-1241](https://linear.app/standard-environments/issue/STA-1241), and changed on
2026-12-25: the sessions were to be kept in an ordinary workflow that an admin marked, and now
have a place that belongs to nobody. The app's side is built. No job sends a session yet, and
nothing is collected until an admin turns it on.

## Context

A refinement job's agents work on a machine that is deleted when the job ends, and their
sessions went with it. To improve refinement, the admins need to read those sessions. They
belong to the work of many people.

A refinement or an eval only ever reads a workflow of the person whose job it is. In a workflow
that an admin owns, that admin could have had the sessions of everybody else refined, and they
stood in every admin's list of workflows.

## Decision

1. **A place of the app's own.** One row in `trace_folders` has `keeps_refinement` set, and no
   owner. The constraint `ck_trace_folders_one_owner` asks every other row for exactly one owner,
   present or former, and this one for none. Its runs and saved files work as a workflow's do.
   Their files lie under `users/app/`, where a workflow's have its owner's id (`files_owner`).
2. **Nothing in it is refined.** A job, a lane's switch, a setting and a retry all ask whether the
   workflow's owner is the person asking, and here there is none, so nobody passes, admins
   included. A run that was collected is refused as well, wherever it lies (`named_run`). Its end
   is not sent to the refinement service either.
3. **It is in nobody's list.** `_listed` in `services/traces.py` finds the workflows a person owns
   or has a share of. `_opened` finds this one too, for the role `admin` alone, and only by its
   id. So it is in no list of workflows, and it can't be renamed, shared, given a key or deleted.
4. **Admins read it on the Workflow refinement plugin card.** Settings → Plugins → Workflow
   refinement shows the collected runs below the form, opens one and downloads it. It is there for
   the role `admin` alone (`capabilities.isOwner`), not for a dev, and `/refinement-sessions`
   answers nobody else. The Evaluations → Refinements section (`?section=refinements`) is open to
   everyone, and `?section=refinement-sessions` redirects there.
5. **An admin turns collecting on and off there.** It starts off, and the first time on makes the
   row. `collecting` says whether new sessions come in; off leaves those that are there.
6. **A job sends its own sessions and names nothing.** `POST /jobs/{id}/session`
   ([ADR-0092](adr-0092-refinement-job-admission.md), decision 5) takes one batch of one
   session, as a live workflow does. The app takes the rest from the job's rows. While collecting
   is off it answers 204 before it reads the body.
7. **One run for each job, one lane for each workflow.** The lane is the workflow's name with
   the first 8 characters of its id, and a second one ending in ` evals` is for its evals. So
   no lane holds the work of two people. A job's later batches stay in the lane of its first,
   also after a rename. The run ends with the job.
8. **Each run goes with the workflow it is of.** `trace_runs.source_workflow_id` cascades from
   that workflow, so the runs go on the date of
   [ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md) in the same transaction. A trigger
   asks the worker to delete the run's folder, because its files lie under the collection, which
   stays. Until that date the admins can still read them.
9. **Owners are told, not asked.** The guide says it, and so does the owner's page of refinement
   settings.

## Alternatives considered

- **An ordinary workflow that an admin marks,** as first built. It stood among that admin's own
  workflows and in every other admin's list, and its owner could have had other people's sessions
  refined. It also hung on one person: an owner who lost the role could no longer open it, and
  nobody else could turn it off.
- **The same mark, left out of each list.** The row would still be an admin's, so each press and
  each check would have to know the mark.
- **Tables of their own.** They would repeat what a run, its sessions and its saved files have.
- **A setting that names the place.** Changing it would take a release.
- **One lane for all evals.** It would mix the work of several people in one lane.
- **Let the job name the lane and the run.** An agent works on that machine. It could then write
  into the run of another person's job.

## Consequences

- Whoever can use one admin's session can read parts of many people's traces and repositories
  (TM-41 in the [threat model](../architectures/security-threat-model.md)).
- Whoever reads `trace_folders` has to allow for a row with no owner, in the past or now.
- An admin who leaves or loses the role changes nothing here.
- An owner's [download](../architectures/trace-data.md#downloading-a-workflow-sta-1417) does not
  hold what was collected of their refinements.
- A lane's name holds the name of the workflow it is of, and goes when its last run does.
- The migration can't be undone while the collection's row is there.
- The app masks known shapes of secrets again before it stores a session. Another secret is
  stored as it was sent.
