---
type: adr
title: "ADR-0093: A workflow's owner says when a run has ended, and the app delivers it"
description: "One event per run, sent by the workflow's owner to the run's end route, kept in the same transaction as the end, and delivered to the refinement service until it answers."
resource: "services/worker/src/ge_worker/run_end_events.py"
tags:
  - adr
  - refinement
  - traces
  - workflows
status: stable
timestamp: "2026-12-23"
sources:
  - "services/worker/src/ge_worker/run_end_events.py"
  - "services/api/src/ge_api/services/trace_ingest.py"
  - "services/api/src/ge_api/services/run_end_calls.py"
  - "packages/ge-cli-core/src/ge_cli_core/workflow_outcomes.py"
  - "cli/src/ge_cli/_workflow.py"
  - "services/api/src/ge_api/services/workflow_events.py"
  - "services/api/src/ge_api/routers/workflows.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "web/src/data/workflow-runs-client.ts"
related:
  - "okf/adrs/adr-0047-stripe-usage-meter-delivery.md"
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/trace-data.md"
  - "okf/runbooks/refinement-service.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1364"
  - "https://linear.app/standard-environments/issue/STA-1372"
  - "https://linear.app/standard-environments/issue/STA-1421"
  - "https://linear.app/standard-environments/issue/STA-1616"
  - "https://linear.app/standard-environments/issue/STA-1940"
---

# ADR-0093: A workflow's owner says when a run has ended, and the app delivers it

## Status

Accepted on 2026-12-23 for
[STA-1364](https://linear.app/standard-environments/issue/STA-1364). The app keeps the
events. It sends none until the refinement service's address is set, and it is not set in
production.

## Context

A refinement round should start when a run of the workflow is over. The app can't see that.
A run is many agents that start and stop, and `POST /workflows/{id}/end` is also called by
the `se` CLI each time a session it opened closes. Only the workflow knows its last step.

The refinement service ([ADR-0086](adr-0086-refinement-service.md)) can be down or
restarting when a run ends, and a lost event would be a round that never starts, with
nothing to show why.

## Decision

1. **The owner says it.** The workflow sends `type: workflow.run.ended` and `version: 1`
   with the run it ends, on the route that ends runs today. The app never guesses an end,
   from silence, from a closed agent or from a merged pull request. The rules for the sender
   are in [trace data](../architectures/trace-data.md#the-run-ended-event-sta-1364).
   `se workflow done` counts as the owner saying it, since the user or their agent runs it
   because the work is over. So it sends the event (decided 2026-12-25), also when it had to
   save the end and the hooks send it later. The page's End run button also counts as the
   owner saying it and sends the event while signed in (STA-1616; no
   `workflow_run_event_calls` row is written since no API key is used). The end a closing
   session sends stays plain.
2. **`type` and `version` make the difference.** Without them the call is a plain end, as
   before: it ends the run and nothing comes of it. The answer's `event_id` is then null.
   One without the other, another value, or the two with a CLI session is a 422.
3. **One event for each run.** `workflow_run_events.run_id` is unique. The same call again
   gives back the same `event_id`, also after the run was reopened and ended once more.
4. **Kept with the end.** The row is written under the run's lock, in the transaction that
   sets the run's end. It is also written when the run had ended already, since the CLI's
   own end often comes first. `ended_at` is copied onto the row: a reopened run gets a new
   end, and an event sent twice has to say the same both times.
5. **The control worker delivers it.** It posts to `/events/runs` until the service answers:

   | Answer | What it means | Kept as |
   | -- | -- | -- |
   | 200 | taken | `delivered_at` |
   | 409, 422 | final: other facts under a known id, or not understood | `refused_at`, `facts_changed` or `not_understood` |
   | 401, 403 | the caller was refused | `not_allowed`, sent again |
   | 404 | no such path | `not_found`, sent again |
   | 503 | try later | `try_later`, sent again |
   | any other status | | `error`, sent again |
   | none | not reached, no token, or no answer in 300 seconds | `no_answer`, sent again |

   401, 403 and 404 are sent again because they mean a setting is wrong, on either side,
   and not that the event is.
6. **One queue for each owner, side by side.** An owner's oldest event goes first, and the
   next one only after an answer. One owner's slow answer or failure holds up nobody else.
7. **The wait is the owner's.** It doubles from 5 seconds, the number Stripe's outbox uses
   ([ADR-0047](adr-0047-stripe-usage-meter-delivery.md)), and both read it from one place.
   A new event of the owner's ends it: the oldest goes out at once, so after a long outage
   nothing sits behind an old event's wait. If that early try fails too, the wait stays what
   it was. A new event is one without a time: each call first gives one to every event that
   has none, so what comes during the call is still new after it, whatever the clocks say.
   A worker that restarts begins at 5 seconds again.
8. **Nothing is held during the call.** No database connection and no lock is open while the
   service works. It may take 300 seconds, which is Cloud Run's own default request limit:
   after it Google answers in the service's place.
9. **The Batch worker's Google account signs.** The control worker runs as the API's
   account, and the service must be able to tell the two apart. So it makes an identity
   token for `ge-batch-worker`, with the email in it. There is no signed claim, since no
   person is behind the call.
10. **No timer reads the table.** A notice at commit, the next event's own time, a worker's
    start and a reconnected listener are what start a pass. The deployment's one reconcile
    sends the notice again when an event is due.
11. **A refused call says why, and is logged** (STA-1372). The route settles the key, then
    reads the body itself, so a stranger's call costs no parsing and leaves no row. Each call
    with the workflow's own key that means to send an event leaves one: a taken call in the
    event's transaction, a refused one in its own. A body that isn't a JSON object leaves one
    too, since nobody can tell what it was meant to be. The row holds a code and never what the
    caller sent, since that can be a secret in the wrong place. The codes are in
    [trace data](../architectures/trace-data.md#the-run-ended-event-sta-1364).
12. **A workflow's event log is the app's list** (STA-1421). The app's rows are what a page
    holds and its order; the service adds what came of each, by its `id`. So an event the
    service never got is there, and the log still opens while the service is down. The
    service's own list could do neither.
13. **The workflow can report outcomes at either whole-run end** (STA-1940).
    A session close can precede the workflow's final counts. Under the existing run lock,
    the first supplied report fills `trace_runs.outcomes`, even on a repeat. The report
    belongs to the run, so it leaves the event and its delivery payload unchanged.
    [Trace data](../architectures/trace-data.md#the-run-ended-event-sta-1364) describes
    the fields and what readers see.

## Alternatives considered

- **Treat every end as the event.** The CLI ends a run each time it closes, so a round would
  start on half a run.
- **Call the service from the request.** An owner would wait for it, and an event sent
  while it is down would be lost.
- **Drop events while no address is set.** The first ones would be missing, with nothing to
  say so.
- **Give each event its own wait.** After an outage a new event would go out before an older
  one, or wait hours behind it.

## Consequences

- The app can't promise that the event comes after the last batch. Only the sender knows
  which batch is the last.
- The service can get one event twice, also while it still works on the first call. It has
  to tell by the `id`. A repeat has the same facts, only `attempts` may differ, so its answer
  must be the first one's or a 503, never a 409: a 409 is final.
- The wait after a long outage can be as long as the outage was. The runbook says
  [how to end it](../runbooks/refinement-service.md#when-a-run-ended-event-doesnt-arrive).
- On the day the address is set, every event kept until then goes out, oldest first
  ([runbook](../runbooks/refinement-service.md#the-day-the-address-is-set)).
- A local worker sends only from a database of its own, which `mise run dev:db` makes. On
  production's it would give a local service the events and mark them delivered.
- `se workflow done` runs inside the agent's last turn, so a round may miss what is still on
  its way: that turn's last message, and the last steps of sub-agents still at work.
- An `se` older than 0.2.5 sends a plain end for `done`, so its runs start no round.
- An owner who forgets `type` gets a 200 with a null `event_id`, and no round. The log of
  calls can't show it: the CLI's own ends look the same.
- The log of calls grows with every call a key makes. It goes with its workflow, and has no limit.
