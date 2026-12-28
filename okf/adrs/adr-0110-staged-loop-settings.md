---
type: adr
title: "ADR-0110: The app keeps Loop settings until the refinement service is there"
description: "A workflow's owner can save Loop settings before the app has a refinement service address. The app keeps them in workflow_staged_settings and hands them to the service, in order, once it has one: when the owner clicks Send saved settings, saves a setting, or presses a button that starts work."
resource: "services/api/src/ge_api/services/workflow_staged_settings.py"
tags:
  - adr
  - refinement
  - workflows
status: stable
timestamp: "2026-12-28"
sources:
  - "services/api/migrations/versions/20261228_workflow_staged_settings.py"
  - "services/api/src/ge_api/db/tables/workflow_staged_settings.py"
  - "services/api/src/ge_api/services/workflow_staged_settings.py"
  - "services/api/src/ge_api/routers/refinement.py"
  - "services/api/src/ge_api/routers/workflows.py"
  - "services/api/src/ge_api/routers/traces.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0088-workflow-repository-link.md"
  - "okf/adrs/adr-0092-refinement-job-admission.md"
  - "okf/adrs/adr-0108-workflow-lane-deletion.md"
  - "okf/architectures/trace-data.md"
  - "okf/runbooks/refinement-service.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1775"
  - "https://linear.app/standard-environments/issue/STA-1767"
---

# ADR-0110: The app keeps Loop settings until the refinement service is there

## Status

Accepted on 2026-12-28 for [STA-1775](https://linear.app/standard-environments/issue/STA-1775).
It amends decisions 2 and 8 of [ADR-0086](adr-0086-refinement-service.md).

## Context

Loop settings live in the refinement service's database. A copy of the app with no service
address had nowhere to save them, so an owner could not set up a workflow before refinement was
switched on. The principal asked for that on 2026-12-28 (STA-1767): "We should NOT need to turn it
on in order to stage it with the correct data".

Target, Database and the credential choices already have tables in the app. Only a check on the
service address kept their routes closed.

## Decision

1. **One row for each staged setting.** `workflow_staged_settings` has the key
   `(workflow_id, lane, name)`, with an empty `lane` for the workflow's own. Clearing a setting
   deletes its row. The app checks neither the name nor the value against a list: the service's
   registry decides, when it is given them.
2. **Only the owner, and only before the service is there.** The owner reads them with
   `GET /refinement/workflows/{id}/staged-settings` (with optional `lane` for workflow plus one lane,
   or `all_lanes=true` for workflow plus every lane; combining both returns 422) and saves one with
   `PUT` on `.../{name}`. A save
   takes a signed-in browser, so an API key gets 403. Anyone else gets 404. A save for a lane that
   is being deleted gets 409. Once the app has a service address a value gets 409 too, so there is
   one place to save. Clearing still works, or a setting the service never takes could not be
   removed. A setting that a handoff is sending can be neither saved nor cleared (409).
3. **The app's own routes need no service.** Target, Database, credential choices and staged
   settings answer with or without an address. `GET /trace-folders/{id}` has the repository links in
   `repository_links` either way. Its `refinement` stays null without an address, which pages read
   as "off".
4. **The handoff.** With an address, three things first send the workflow's staged settings through the
   service's own `POST settings/{name}`: `POST /refinement/workflows/{id}/staged-settings/handoff`,
   triggered only by an explicit owner click on `Send saved settings` when waiting rows remain (never
   from a page-load effect), a press that saves a setting,
   and a press that can start work (`_starts_work`). All three need the owner's signed-in browser. The
   workflow's go before its lanes', and `cli`, `model` and `effort` go last in each, in that order,
   because the service records the CLI in force with a model. Any other press through `_owner_press`
   (turning a lane off, marking a run, the model list, a plan's text or comments) sends nothing, so a
   staged setting can never keep a lane on. Lanes start off at the service, so none can start a round
   before a press that hands over. The presses of an eval do not go through `_owner_press`. An eval
   needs a round, which only comes after one.
5. **A read sends nothing.** `GET /refinement/workflows/{id}/settings` gives the owner what is still
   staged in `staged_left`, with the reason of each refused one, and changes nothing. The browser's
   bridge to the API checks where a request comes from only when it is not a `GET` or `HEAD`, so a
   handoff in a read -- or a page-load effect that auto-POSTs `handoff` after a read -- could be set
   off by a cross-site navigation to the workflow or settings URL, and a staged `group` or
   `master_start` can start paid work. Requiring an explicit `Send saved settings` button click keeps
   handoff gated on user intent.
6. **What the service answers decides each row.** One it takes is deleted. One it refuses (404, 409
   or 422) stays with the service's sentence as its `reason`. After a lane's refused `cli` or `model`,
   that lane's later agent settings wait. After the workflow's, every lane's wait too, since a lane
   can run on the workflow's CLI. Those stay with no reason. When the service gives no answer to one,
   the handoff stops and the request answers 503. That row and those after it stay for the next
   handoff. It may have landed, and sending a value twice is harmless. Every handoff that had rows
   ends with one notice, that one included, which names the rounds the service said had changed.
   A page must not hand over because of such a notice, or a service that keeps failing would be asked
   without end.
7. **A refused setting holds back new work.** Until the owner saves or clears it, a press that can
   start work answers 422 with the service's sentence, whichever lane the setting is for, so no
   round runs, and is paid for, on settings its owner did not choose. A press on a round names no
   lane, so the rule is one for the whole workflow. A refused setting never holds back a save, one of
   `group` or `master_start` included, since the save may be what puts it right.
8. **A handoff claims its rows and holds no connection.** One short transaction locks the workflow,
   puts a `claim_id` and a `claim_until` 10 minutes ahead on each row, and commits. The calls follow,
   with no lock and no database connection. A second short transaction deletes the rows that were
   taken, stores the reasons and releases the rest, and does so too when a call got no answer. It
   changes only rows that still have its `claim_id`. Cloud Run ends a call after 5 minutes, unless a
   release of the service sets another limit, and the handoff starts none once 4 minutes are over. So
   no call outlasts the claim. The request then answers 503, and the next handoff sends the rest. A
   handoff whose process died holds its rows until the 10 minutes are over.
9. **Nobody waits for a claim.** While one is active, another handoff, a save of a setting and a press
   that can start work answer 409, "Saved settings are being sent to Refinement. Try again in a
   moment." Every other press works as usual, turning a lane off included.
10. **The owner's own save replaces a refused row.** The save's handoff sends the old value once more.
    If it is not taken, its row stays claimed, for another 10 minutes, while the new value is sent. The
    row is then deleted, or released if the service refused the new value or the call could not be
    sent. If the call was sent and got no answer the row is deleted, since the save may have landed. So
    no other tab can put the old value back over the new one in that time.
11. **Deleting a lane does not wait either.** It deletes the lane's staged rows and queues the lane's
    removal at the service. A handoff that is open may still send one of them. The service is asked to
    remove the lane an hour or more after it was asked to stop it (`LAST_TOKEN`), and by then the
    handoff's claim is over.

## Why a claim

`_owner_press` holds no database connection while the service answers. Without a claim, one request
could read a staged model, a second could hand it over and then save a newer one, and the first
request's late call would put the old one back.

The first version of this change held the rows `FOR UPDATE` over the calls instead. Review of the
pull request found two faults in that. Each waiting request kept one of the process's 15 pooled
connections, so one workflow with a refused setting and 15 open requests could stop every other
request. And saving `group` can make the service ask the app to admit a job, which locks the
workflow's row: a staged clear or a lane delete that held that row while it waited for the handoff
made the two wait for each other.

What a claim costs:

- A press can answer 409 because of the owner's own other tab, and has to be repeated.
- After a crash in the middle of a handoff, the workflow's saves and presses that start work answer
  409 for up to 10 minutes.
- A handoff that is still sending after 4 minutes answers 503 and needs another press for the rest.
- When Cloud Run ends a call the service may still finish it. That value can land late, as after any
  save that got no answer.

## Alternatives considered

- **Connect the service with every lane off.** It needs the first release of the service and the
  principal's yes to TM-40, and the principal asked to set things up before that.
- **Keep drafts in the browser.** They would be missing on another device and never reach the
  service.
- **Send the rows with no claim,** and delete each one only if it is unchanged. The rows do not change
  during a handoff, so this does not stop the late call described above.
- **Hold the rows locked over the calls.** See "Why a claim".

## Consequences

- A copy of the app that never gets an address keeps the settings and does nothing with them.
- Deleting a lane deletes its staged settings at once
  ([ADR-0108](adr-0108-workflow-lane-deletion.md)). A deleted workflow's go with its other rows.
- The workflow download has no staged settings, as it has no repository link, database or
  credential choice.
- A mistake in a staged value shows only at the handoff, since the app does not check values.
- Dropping the table on a downgrade loses what is still staged.
