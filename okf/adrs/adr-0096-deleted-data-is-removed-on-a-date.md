---
type: adr
title: "ADR-0096: What a person deletes is kept for 30 days, then removed"
description: "A deleted workflow or a closed account gets a date. It is shut and its refinement jobs are told to stop at once. Its traces, and what the refinement service holds, are deleted on that date, or sooner when the owner asks. Files of uploaded traces go at a later cleanup."
resource: "services/worker/src/ge_worker/data_removals.py"
tags:
  - adr
  - refinement
  - workflows
  - identity
status: stable
timestamp: "2026-12-24"
sources:
  - "services/worker/src/ge_worker/data_removals.py"
  - "services/worker/src/ge_worker/run_end_events.py"
  - "services/api/src/ge_api/services/data_removals.py"
  - "services/api/src/ge_api/services/traces.py"
  - "services/api/src/ge_api/db/tables/data_removals.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "services/api/src/ge_api/routers/workflows.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0093-workflow-run-ended-event.md"
  - "okf/adrs/adr-0099-refinement-sessions-kept-for-the-admins.md"
  - "okf/architectures/trace-data.md"
  - "okf/runbooks/refinement-service.md"
  - "okf/runbooks/workos-identity-lifecycle.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1417"
---

# ADR-0096: What a person deletes is kept for 30 days, then removed

## Status

Accepted on 2026-12-24 for
[STA-1417](https://linear.app/standard-environments/issue/STA-1417). It says how
[ADR-0086](adr-0086-refinement-service.md) decision 7 is done.

## Context

Deleting a workflow removed the app's rows at once, and left the files of uploaded traces to
a later cleanup. What the refinement service holds for it stayed, and a job already started
ran on. Closing an account removed neither, and people it had shared a workflow with could
still read it. The service can be down when either happens, and it can't delete what a
running job is still writing. A person may also want a copy of their data before it is gone.

## Decision

| What | When it goes |
| -- | -- |
| The workflow itself, for its owner and everyone it was shared with; its keys, shares and saved database connections | at once |
| Its running jobs | they are told to stop at once |
| Its evals | their owner can read them until the date |
| Its groups, runs and traces, the files of its live runs, and what the service holds | on the date, or sooner when the owner asks |
| The sessions of its refinement jobs that are [kept for the admins](adr-0099-refinement-sessions-kept-for-the-admins.md) | with the workflow's row; the admins can read them until then. What the service holds of them goes about an hour later |
| The files of its uploaded traces | at the first content-store sweep after that, which an operator runs |

1. **Kept for 30 days.** The number is `KEPT_DAYS` in `services/data_removals.py`, once.
2. **One row for each removal.** `data_removals` holds the owner, the workflow (empty for an
   account), its name, the date and how far it came. It has no foreign key: it is still
   needed when the workflow and the account are gone. A workflow's row is written in the
   transaction that deletes it. When its traces go on the date, a second row, due at once, names
   the lanes that kept its refinement jobs' sessions
   ([ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md), decision 5). It holds the
   deleted workflow's id and not only the other one's, which would read as a date for all of that.
3. **It is shut at once.** In that same transaction the keys made for the workflow are
   revoked, its shares and saved database connections deleted, and its `owner_id` moves to
   `former_owner_id`. Whatever asks for the owner then refuses it, to the people it was
   shared with too. Rows that outlive a workflow stop naming it, as if its row was deleted.
   Its evals are the service's and are read by person, so they stay open to their owner.
4. **Its jobs are told to stop at once.** The control worker asks the service to stop them,
   and asks again until it says that none is left. While the service can't be reached a job
   runs on with its access, and ends at the latest as
   [ADR-0092](adr-0092-refinement-job-admission.md) says.
5. **The app's own part goes on the date.** The reconcile that runs already deletes the
   workflow's row, and with it its groups, runs and traces, as a deletion did before. The
   files of live runs are deleted right after. Those of uploaded traces are shared by their
   content, so they are only listed for the sweep, as before. An upload not converted yet is
   listed at the deletion and not on the date: it is the unmasked original and may hold
   secrets. None of this waits for the service, or needs its address.
6. **The service's part goes on the date, and at least an hour after the stop.** A stopped job
   can go on writing as long as its last storage token lives, which is an hour.
7. **Every answer but "done" is asked again.** The wait doubles from 5 seconds, as for
   [run-ended events](adr-0093-workflow-run-ended-event.md), and the row keeps the reason. If
   the service finds a job open on the date, it deletes nothing, and the worker starts over
   with the stop. Both calls can be repeated without harm, so nothing is final. The reconcile
   sends a lost wake again.
8. **Only the worker whose database it is asks the service.** A developer's worker can run on
   production's database with a refinement service of its own, which would answer "removed"
   for what production's still holds. So a local worker asks only for a database made by
   `dev:db`, and production's worker asks for all of production's, whoever deleted it. What
   a developer's own service holds stays with it.
9. **The reconcile finds closed accounts.** The code that closes one is not in every build,
   so the reconcile dates each account with a deleted sign-in and no date, and shuts its
   workflows. One row covers the account and everything in it. An account whose sign-in was
   deleted before `ACCOUNTS_SINCE`, the day this was released, is left as it is, its shares
   too: the guide then said that closing an account does not delete its workflows.
10. **An account opened again loses its date** with the next reconcile, and closed once more
    it gets a new one. The worker also looks when it acts, so nothing goes in between. The
    operator who opens it
    [gives its workflows back](../runbooks/workos-identity-lifecycle.md#deletion-reconciliation).
11. **The owner can bring the date forward,** with `DELETE /workflows/{id}/kept`, and see what
    is still kept with `GET /workflows/kept`. Nobody can put it off, and there is no undo.
12. **The row stays afterwards, without the names.** It says when the data was removed, and
    keeps the reconcile from dating the same account again.

## Alternatives considered

- **Remove at once.** A person could take no copy, and a job still writing would leave files
  behind.
- **Delete the traces at once and keep only the service's part.** That is what deleting did.
  A copy made later would have the refinements without the runs they came from.
- **A "deleted" mark beside the owner.** Every read would have to ask for it, and the one that
  forgets shows a deleted workflow. Without an owner, the reads that ask for one refuse it
  already.
- **The date on the workflow's own row.** The row goes with its data, and a closed account has
  none.
- **A row for each stack on the database,** as trace groups are marked with theirs. Stacks come
  and go: the row of one that no longer runs would wait for good, with the workflow's name.
- **Call the service from the request.** The person would wait for it, and a deletion made
  while it is down would be lost.
- **Give up after a refusal, as for events.** An event that is never sent costs one round. A
  removal that is never sent keeps a person's data.

## Consequences

- Code that finds a workflow by its ID alone has to ask whether it still has an owner. The
  column's type says so.
- A deleted workflow can't be opened again by its owner, and its name is free at once.
- Database backups hold deleted rows for 7 days more. The content store's bucket keeps old
  versions with no end, so a swept file of an uploaded trace can still be restored there.
- With no service address nothing is sent. The rows wait, and on the day the address is set
  the ones past their date go out. The service answers "removed" for what it never had.
- Pull requests and branches stay in the person's repository, and the app keeps what was
  charged.
- A removal the service refuses again and again is only visible in its row. The runbook says
  [what to look at](../runbooks/refinement-service.md#when-a-removal-doesnt-go-through).
- A `users` row deleted by hand, with no deleted sign-in, dates nothing. No code in this
  repository deletes one.
