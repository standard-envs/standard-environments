---
type: adr
title: "ADR-0110: The app keeps Loop settings until the refinement service is there"
description: "A workflow's owner can save Loop settings before the app has a refinement service address. The app keeps them in workflow_staged_settings and hands them to the service, in order, on the owner's first settings read or press once it has one."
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
4. **The handoff.** With an address, the owner's settings read and every press through
   `_owner_press` first send the workflow's staged settings through the service's own
   `POST settings/{name}`. The workflow's go before its lanes', and `cli`, `model` and `effort` go last in
   each, in that order, because the service records the CLI in force with a model. A read with an
   API key sends nothing, since no key may press a button. Lanes start off at the service, so none
   can start a round before such a press. Starting an eval does not go through `_owner_press`. It
   needs a round, which only comes after one.
5. **What the service answers decides each row.** One it takes is deleted. One it refuses (404, 409
   or 422) stays, and the settings read lists it in `staged_left` with the service's sentence. After
   a refused `cli` or `model`, later agent settings wait, a lane's too since it can run on the
   workflow's CLI, and are listed with no reason. With no answer every row stays, and the read or
   press answers 503. Sending a value twice is harmless.
6. **A refused setting holds back new work.** Until the owner saves or clears it, a press that can
   start work (`_starts_work`) answers 422 with the service's sentence, whichever lane the setting
   is for, so no round runs, and is paid for, on settings its owner did not choose. Saving settings,
   editing the model list, marking a run and turning a lane off go through. When the service takes
   the owner's own save of that setting, the old row is deleted, so it can never overwrite the newer
   value.
7. **The rows are locked while they are sent.** The handoff reads them `FOR UPDATE` in a transaction
   of its own, after the press has released the workflow's lock, and commits when all are answered.

## Why the lock is held over the calls

`_owner_press` otherwise holds no database connection while the service answers. Without the lock,
one request could read a staged model, a second could hand it over and then save a newer one, and the
first request's late call would put the old one back.

What it costs:

- A handoff keeps one of the process's pooled connections until the service has answered for every
  row. Each other settings read or press of that workflow waits with a connection of its own.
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
