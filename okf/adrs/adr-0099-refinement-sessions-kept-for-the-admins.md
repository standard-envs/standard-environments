---
type: adr
title: "ADR-0099: The sessions of refinement jobs are kept in one workflow for the admins"
description: "An admin marks one of their workflows. The sessions that agents run in anybody's refinement and eval jobs are then kept there as ordinary runs. Every admin can read it, nobody can be given a share of it, and each run is deleted with the workflow it is of."
resource: "services/api/src/ge_api/services/refinement_collected.py"
tags:
  - adr
  - refinement
  - workflows
  - authorization
status: stable
timestamp: "2026-12-24"
sources:
  - "services/api/src/ge_api/services/refinement_collected.py"
  - "services/api/src/ge_api/services/trace_ingest.py"
  - "services/api/src/ge_api/services/traces.py"
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/routers/internal_refinement.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "services/api/src/ge_api/db/tables/data_removals.py"
  - "services/api/migrations/versions/20261224_refinement_sessions_kept.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
  - "services/worker/src/ge_worker/data_removals.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0092-refinement-job-admission.md"
  - "okf/adrs/adr-0096-deleted-data-is-removed-on-a-date.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/security-threat-model.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1241"
---

# ADR-0099: The sessions of refinement jobs are kept in one workflow for the admins

## Status

Accepted on 2026-12-24, as part of
[STA-1241](https://linear.app/standard-environments/issue/STA-1241). The app's side is
built. No job sends a session yet, and nothing is kept until an admin marks a workflow.

## Context

A refinement job's agents work on a machine that is deleted when the job ends, and their
sessions went with it. To improve refinement, the admins need to read those sessions, and
later to refine them like any other run. They belong to the work of many people.

## Decision

1. **One ordinary workflow, marked by an admin.** `PUT /trace-folders/{id}/refinement-sessions`
   sets `trace_folders.keeps_refinement` on a workflow the admin owns. A unique index allows
   one marked workflow, and marking a second is refused with the name of the first. It is an
   ordinary workflow, so its page, its live runs and its saved files work as they are.
2. **Only the role `admin` reads it.** `_read_access` lets every admin read the marked
   workflow, and nobody else: not a dev, and not its owner once they are no admin. It can't be
   shared, and a shared workflow can't be marked. Only its owner can change or delete it.
3. **A job sends its own sessions and names nothing.** `POST /jobs/{id}/session`
   ([ADR-0092](adr-0092-refinement-job-admission.md), decision 5) takes one batch of one
   session, as a live workflow does. The app takes the rest from the job's rows. Before it reads
   the body it answers 204 when nothing is kept: no workflow is marked, or the job works on the
   marked one, which would otherwise collect the refinements of itself.
4. **One run for each job, one lane for each workflow.** The lane is the workflow's name with
   the first 8 characters of its id, and a second one ending in ` evals` is for its evals. So
   no lane holds the work of two people. A job's later batches stay in the lane of its first,
   also after a rename. The run ends with the job, and its end is sent to the refinement service
   as any other run's is. A lane the service hasn't seen is off there, so nothing is refined until
   the marked workflow's owner turns the lane on or presses Refine.
5. **Each run goes with the workflow it is of.** `trace_runs.source_workflow_id` cascades from
   that workflow, so the runs go on the date of
   [ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md) in the same transaction. A trigger
   asks the worker to delete the run's folder, because its files lie under the marked workflow,
   which stays. Until that date the admins can still read them. What the refinement service holds
   of them lies under the marked workflow too, so in that transaction `remove_trace_folder` also
   writes one row in `data_removals`, due at once: the marked workflow's owner, the workflow that
   went, the marked one (`kept_in`) and the names of the lanes there (`lanes`). The control worker
   asks the service to stop each of those lanes, and an hour later to remove each.
6. **Owners are told, not asked.** The guide says it, and so does the owner's page of refinement
   settings.

## Alternatives considered

- **A setting that names the workflow.** Changing it would take a release.
- **A table and a page of their own.** Both would repeat what a workflow has, and refining these
  runs would need a third way in.
- **One lane for all evals.** It would mix the work of several people in one lane.
- **Let the job name the lane and the run.** An agent works on that machine. It could then write
  into the run of another person's job.

## Consequences

- Whoever can use one admin's session can read parts of many people's traces and repositories
  (TM-41 in the [threat model](../architectures/security-threat-model.md)).
- Taking the mark away stops the keeping and leaves the runs. The workflow is then an ordinary
  one of its owner's again, who can share it. Its runs still go with the workflows they are of.
- An owner who is no admin any more can't open the workflow or take its mark away. The other
  admins still read it and sessions still arrive, but none of them can take the mark away. That
  takes giving the role back, or an operator.
- An owner's [download](../architectures/trace-data.md#downloading-a-workflow-sta-1417) does not
  hold what was kept of their refinements.
- The marked workflow's owner can refine a kept run, as any of theirs. The refinement service
  then holds its own copy of it, which goes with its lane about an hour after the run.
- A lane's name holds the name of the workflow it is of. The marked workflow's own rounds and
  saved choices keep it after that workflow is deleted, as a round outlives its own workflow.
- What an admin's refinement put in a pull request is not deleted with the run.
- The app masks known shapes of secrets again before it stores a session. Another secret is
  stored as it was sent.
