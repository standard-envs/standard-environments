---
type: adr
title: "ADR-0110: The app keeps Loop settings until the refinement service is there"
description: "A workflow's owner can save Loop settings before the app has a refinement service address. The app keeps them in workflow_staged_settings and hands them to the service, in order, on the owner's first settings read once it has one, or first press that saves a setting or starts work."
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
   `GET /refinement/workflows/{id}/staged-settings` and saves one with `PUT` on `.../{name}`. A save
   takes a signed-in browser, so an API key gets 403. Anyone else gets 404. A save for a lane that
   is being deleted gets 409. Once the app has a service address a value gets 409 too, so there is
   one place to save. Clearing still works, or a setting the service never takes could not be
   removed.
3. **The app's own routes need no service.** Target, Database, credential choices and staged
   settings answer with or without an address. `GET /trace-folders/{id}` has the repository links in
   `repository_links` either way. Its `refinement` stays null without an address, which pages read
   as "off".
4. **The handoff.** With an address, three things first send the workflow's staged settings through the
   service's own `POST settings/{name}`: the owner's settings read, a press that saves a setting, and
   a press that can start work (`_starts_work`). The workflow's go before its lanes', and `cli`,
   `model` and `effort` go last in each, in that order, because the service records the CLI in force
   with a model. A read with an API key sends nothing, since no key may press a button. Any other
   press through `_owner_press` (turning a lane off, marking a run, the model list, a plan's text or
   comments) sends nothing either, so a staged setting can never keep a lane on. Lanes start off at
   the service, so none can start a round before a press that hands over. The presses of an eval do
   not go through `_owner_press`. An eval needs a round, which only comes after one.
5. **What the service answers decides each row.** One it takes is deleted. One it refuses (404, 409
   or 422) stays, and the settings read lists it in `staged_left` with the service's sentence. After
   a lane's refused `cli` or `model`, that lane's later agent settings wait. After the workflow's,
   every lane's wait too, since a lane can run on the workflow's CLI. Those are listed with no
   reason. With no answer every row stays, and the read or press answers 503. Sending a value twice
   is harmless.
6. **A refused setting holds back new work.** Until the owner saves or clears it, a press that can
   start work answers 422 with the service's sentence, whichever lane the setting is for, so no
   round runs, and is paid for, on settings its owner did not choose. A press on a round names no
   lane, so the rule is one for the whole workflow. A refused setting never holds back a save, one of
   `group` or `master_start` included, since the save may be what puts it right. The owner's own save of that
   setting deletes the old row in the transaction that is open while the service answers. If the
   service refuses the save, or the save could not be sent, the old row stays. If it was sent and got
   no answer the row goes, since the save may have landed. So the old value can never overwrite the
   newer one.
7. **The rows are locked while they are sent.** The handoff reads them `FOR UPDATE` in a transaction
   of its own, after the press has released the workflow's lock, and commits when all are answered.

## Why the lock is held over the calls

`_owner_press` otherwise holds no database connection while the service answers. Without the lock,
one request could read a staged model, a second could hand it over and then save a newer one, and the
first request's late call would put the old one back.

What it costs:

- A handoff keeps one of the process's pooled connections until the service has answered for every
  row. Each other settings read, and each press that hands over, waits with a connection of its own.
- An owner's save of a refused setting keeps its connection too, until the service has answered.
- Deleting a lane during a handoff waits for it, while holding the workflow's lock. Runs of that
  workflow cannot start until both are done.
- Saving `group` or `master_start` can wake a machine, and such a call has no 10-second limit. The
  service's own request timeout ends it.

A workflow normally pays this once. It pays again only while a refused row is left, and then for the
rows that are left.

## Alternatives considered

- **Connect the service with every lane off.** It needs the first release of the service and the
  principal's yes to TM-40, and the principal asked to set things up before that.
- **Keep drafts in the browser.** They would be missing on another device and never reach the
  service.
- **Send the rows with no lock,** and delete each one only if it is unchanged. The rows do not change
  during a handoff, so this does not stop the late call described above.

## Consequences

- A copy of the app that never gets an address keeps the settings and does nothing with them.
- Deleting a lane deletes its staged settings at once
  ([ADR-0108](adr-0108-workflow-lane-deletion.md)). A deleted workflow's go with its other rows.
- The workflow download has no staged settings, as it has no repository link, database or
  credential choice.
- A mistake in a staged value shows only at the handoff, since the app does not check values.
- Dropping the table on a downgrade loses what is still staged.
