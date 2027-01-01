---
type: adr
title: "ADR-0086: One separate private service refines workflows"
description: "One private service with its own build and deploy may run beside the app. The app keeps the pages, access, keys, balance and GitHub access, and each side proves who it is on every call to the other."
tags: [adr, hosting, workflows, authorization]
timestamp: "2026-12-22"
status: stable
related:
  - "okf/adrs/adr-0062-public-core-private-hosted-boundary.md"
  - "okf/adrs/adr-0083-combined-hosted-release.md"
  - "okf/adrs/adr-0046-prepaid-launch-gate.md"
  - "okf/adrs/adr-0028-deploys-ship-on-a-release.md"
  - "okf/adrs/adr-0110-staged-loop-settings.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1356"
  - "https://linear.app/standard-environments/issue/STA-1241"
  - "https://linear.app/standard-environments/issue/STA-1631"
  - "https://linear.app/standard-environments/issue/STA-1693"
  - "https://linear.app/standard-environments/issue/STA-1641"
  - "https://linear.app/standard-environments/issue/STA-1651"
  - "https://linear.app/standard-environments/issue/STA-1653"
  - "https://linear.app/standard-environments/issue/STA-1652"
  - "https://linear.app/standard-environments/issue/STA-1657"
  - "https://linear.app/standard-environments/issue/STA-1709"
  - "https://linear.app/standard-environments/issue/STA-1713"
  - "https://linear.app/standard-environments/issue/STA-1774"
  - "https://linear.app/standard-environments/issue/STA-1871"
  - "https://linear.app/standard-environments/issue/STA-1893"
  - "https://linear.app/standard-environments/issue/STA-1898"
---

# ADR-0086: One separate private service refines workflows

## Status

Accepted on 2026-12-22 for [STA-1356](https://linear.app/standard-environments/issue/STA-1356),
part of [STA-1241](https://linear.app/standard-environments/issue/STA-1241). It makes one
exception to [ADR-0062](adr-0062-public-core-private-hosted-boundary.md), which allowed
no new service, and to [ADR-0083](adr-0083-combined-hosted-release.md), which keeps
every deployment in this repository. Both also describe one production database; that
stays true of the app. Everything else in both stands.

This records the target design. `infra/refinement` declares the service's cloud resources
([control plane](../architectures/gcp-control-plane.md#refinement-service-2026-12-22)), and the
app's side of decision 3 is built for reads, for run-ended events, for a lane's switch and
settings, since STA-1440 for Refine, Mark and a build's retry, since STA-1398 for a
comment on a plan, since STA-1422 for a plan's revise, edit, approve and send, since STA-1394 for
one person's evals and Cancel, since STA-1401 for a pull request's retry and a round's patch and,
since STA-1402, for a group's master now and again
([runbook](../runbooks/refinement-service.md)). Of decision 2's pages, one workflow's
own (STA-1395) shows its runs and their rounds from those reads, and its loop settings page
(STA-1396) shows and saves the workflow's and each lane's. The owner's buttons on the first are
drawn from the records' actions, those of its Master plan card (STA-1402) among them, and so are
the comment box of a round's plan page (STA-1398), its buttons and editor (STA-1422) and its build
buttons (STA-1401).
STA-1394 adds the list of evals and one eval's page. An eval belongs to no workflow, so the
claim for it names the person looking as the owner and no workflow. Both pages read again when
the person's `refinement_evals` notice arrives. STA-1397 draws each gate round's checks, scores
and team run on that page, from the same read. It also reads each round's reasons and each task's
files, and takes the owner's Accept, Take or Drop of a task, which the service carries out. The
app sends the name and GitHub ID shown for Accept and Take so a same-name replacement
can be distinguished ([STA-1659](https://linear.app/standard-environments/issue/STA-1659)).
Drop needs neither. The service names a repository only to
a claim that names the eval's workflow, and no record says which that is, so the app names the
caller's own, one claim's worth at a time, until the service knows the eval's.
Retry team build (STA-1895) uses the same search for the owner's workflow.
The app reads the parent round to check lane removal and scope credential choices.
It signs the start for that workflow and keeps the credential IDs in the app
([ADR-0092](adr-0092-refinement-job-admission.md), decision 16).
The service owns the retry decision, saved roles and gates.
Since STA-1401 the app also asks GitHub how a
round's pull request stands, each time a page asks, with a token that reads pull requests and
nothing else; no record or table holds the answer.
Since STA-1403 a person also starts a refinement from one run, at
`/tasks/workflows/<id>/refine`, and the workflow's page lists those: the app sends the run's
id and times and the linked repository's id and folder from its own rows.
For STA-1690, when `Start` or a saved row's `Try again` receives HTTP 409, the
browser offers `Start again` to mint a fresh draft ID explicitly without sending a
request, changing the old row or parsing error text. This separates starting a fresh
request from continuing an unanswered reservation, which the service keeps governing
through `plan_at_work` (a 200 result with saved waiting state, distinct from HTTP 409).
[STA-1871](https://linear.app/standard-environments/issue/STA-1871) adds the owner-only
`GET /refinement/eval-library` and `GET /refinement/eval-library/{task_id}` reads. Their
claim names the caller as owner and no workflow, as for an eval. The list forwards the
service's cursor, limit, search, project, workflow, task status, publication and
file-availability filters, and the detail returns one library task with its eval, tasks,
gate rounds and sanitized files. Malformed cursors and task IDs answer 404 `Eval not
found`, and invalid filters answer 422, before the service is called (decisions 2–3, 5).
[STA-1893](https://linear.app/standard-environments/issue/STA-1893) adds the owner-scoped
UUID task detail page at `/tasks/eval-library/[taskId]`, gated by `RefinementAvailability`
and refreshed live on `refinement_evals`. It reads `GET /refinement/eval-library/{task_id}`
through `fetchEvalLibraryTask`, renders provenance, confirmed/unconfirmed HTTPS PR history,
saved map links, gate rounds with reasons, and original task files with `All files`/`Tests`
filtering and binary/truncated/withheld/missing states (decisions 2–3, 5, 8).
Evaluations → Eval library (STA-1872) reads the list route with search, project, status, publication and file filters and cursor pagination, grouping rows by viewer-local day; each row links to its task anchor on the parent eval page.

[STA-1898](https://linear.app/standard-environments/issue/STA-1898) adds the owner-only
`GET /refinement/evals/{eval_id}/resume-form` and `POST /refinement/evals/{eval_id}/resume`
routes. Both find the eval as the target read does, by naming the caller's own workflows one
claim's worth at a time. The `GET` adds the workflow and lane of the eval's round, which the
page needs to list the owner's sign-ins and keys. The `POST` keeps the credential picked for
each role under the request `id`
([ADR-0092](adr-0092-refinement-job-admission.md), decision 16) and sends the service only that
`id` and the time limits the caller supplied (decisions 2–3). When the form refuses, the `POST`
reads no round and keeps no pick, so a request sent again after a lost answer still reaches the
service.

[STA-2071](https://linear.app/standard-environments/issue/STA-2071) adds the owner's EDD
whiteboard routes under `/refinement/edd`. Their reads and previews sign a claim that may not
act, and a stored change tells the owner's eval pages
([ADR-0133](adr-0133-hosted-edd-whiteboard.md)).
[STA-2072](https://linear.app/standard-environments/issue/STA-2072) adds the
owner's Eval Planner catalog and draft proxy routes. Their signed reads cannot
act; successful and uncertain draft presses notify the owner's evals subject. See
[ADR-0134](adr-0134-hosted-eval-planner.md).

STA-1399 adds the form that starts an eval from
a round: its read and its start name that round's workflow, for the workflow's owner alone.
[STA-1897](https://linear.app/standard-environments/issue/STA-1897) uses the library's
owner claim to read editable settings from an eval or task. The round start keeps its
workflow claim and adds an optional `variation_of`. The service checks the source
against the owner and round on first submission and records the immediate parent.

[STA-1890](https://linear.app/standard-environments/issue/STA-1890) keeps the choice of
sanitized starting states with the service. For a MAC team, the owner can choose a pack
from the round's form. The page sends its ID and base environment together. The service
checks the offer and base when the eval starts.

STA-1442 adds the owner's read of the map an eval made of its workflow. The page draws a saved
map for an ended map-only eval or a failed eval, with setup and trial outlook when supplied
(STA-1866). STA-1886 adds owner-only `GET /refinement/evals/{eval_id}/build-form` and
`POST /refinement/evals/{eval_id}/build`, resolving the parent eval's owning workflow from
caller-owned claims (and `/v1/rounds/{round_id}` when needed), saving per-eval role credentials
under that workflow, and accepting only the action UUID, roles, and the 12 build-only fields
while keeping live team trials off. The map card links completed map-only evals to
`/tasks/workflows/{workflowId}/rounds/{roundId}/eval?map={evalId}` with locked plain-text mapped
inputs and an isolated per-map session draft key. The app keeps no copy of the record format's
definition as a file (decision 5); the pages' schemas in `web/src/data/refinement-client.ts` are
what it keeps of it.

[STA-1896](https://linear.app/standard-environments/issue/STA-1896) lets the owner choose, for a
team's eval, between mapping its workflow and building from a fresh map. The service offers the two
as form actions with the roles and CLIs each takes, and the app sends an explicit `map_only` for
either. A service that does not offer both is only asked to map (decisions 2–3).

STA-1887 uses the same signed workflow boundary for a read-only team draft
check. The app forwards typed edits and the published commit. The service
validates the draft on preview and again on Start. See
[ADR-0128](adr-0128-hosted-eval-team-drafts.md).

[STA-1631](https://linear.app/standard-environments/issue/STA-1631) adds model-list
writes to the signed workflow owner path. The refinement service stores one list per
owner and supplies its validation and settings records (decisions 1–3).

[STA-1693](https://linear.app/standard-environments/issue/STA-1693) uses that list
on a lane's run rows when the service offers the owner an optional agent on Refine.
The app sends the choice with that press and leaves saved settings unchanged.

[STA-1641](https://linear.app/standard-environments/issue/STA-1641) adds the read of
the hosted Refinements list. The app forwards one document per signed batch of readable
workflows. The service scopes records to the claimed workflows and supplies the card
groups, draft visibility and actions (decisions 2–3).

The selected round's app read also returns its historical repository when the hosted
round and detail identify that round, and its saved admission matches the app round ID,
workflow, owner and lane. The app supplies the saved name, folder and commit. A master
with an explicit null lane matches the empty stored lane. The workflow permission
check precedes the service read. The plan page displays the saved target as text.

[STA-1651](https://linear.app/standard-environments/issue/STA-1651) renders the signed
list in Evaluations → Refinements. The service selects the groups, text, round order
and plan to open. The app combines batches by the supplied card timestamp. When
the service announces a workflow change, the app checks the viewer's listed-workflow
access before sending a card-list notice on the existing stream (decisions 2–3).

[STA-1653](https://linear.app/standard-environments/issue/STA-1653) uses the signed
round document for the plan page's saved details and report index. The service
selects the display text and supplies counts when the newest version has visible
text (decisions 2–3).

[STA-1709](https://linear.app/standard-environments/issue/STA-1709) shows the
service's optional saved version count and approval summary from the round read
and comment reply. The browser checks it against the round's saved plan metadata
and displays the service's wording (decisions 2–3).

[STA-1713](https://linear.app/standard-environments/issue/STA-1713) previews the
selected version's saved Markdown from the existing signed round document.
The browser displays the text as supplied and computes its UTF-8 byte count
under the same workflow and round access checks as the plan reader (decisions 2–3).

[STA-1714](https://linear.app/standard-environments/issue/STA-1714) shows the service's
failure summary on plan pages and links workflow owners to Settings → Repositories
for the structured `repository`, `repository_changed` and `app_permission` reasons.
Shared readers see the summary alone. The saved repository still comes from the
round read (decisions 2–3).

[STA-1652](https://linear.app/standard-environments/issue/STA-1652) draws Saved rounds
on the workflow's Runs view from the service's tracker selection in the signed detail.
The app groups the supplied rows by viewer-local date and keeps their service order.
It reads lanes separately and refreshes the tracker through the existing refinement
notice (decisions 2–3). Live traces still load on the run page.

[STA-1657](https://linear.app/standard-environments/issue/STA-1657) puts the owner's
replan checkboxes on the tracker rows named by the signed action. The app sends the
displayed group number and the IDs in the owner's tick order. Older actions that omit
the IDs keep the round-history picker (decisions 2–3).

[STA-1943](https://linear.app/standard-environments/issue/STA-1943) uses the existing
workflow, custom refinement, round and card reads for Cloud Batch launch details.
The service supplies the optional phase and worker process ID. The app displays
them as the records change through the existing notices (decisions 2–3, 5).

## Context

The app will let people refine the skills a workflow uses, from the workflow's own
finished runs. That work runs for a long time, in private code. ADR-0062 brings private
code into the app by building it into the app's images. Doing that here would ship each
change to this code only with a release of the app, and would put the code in the
processes that serve every page.

## Decision

1. **One service.** One private service, the refinement service, and the jobs it starts
   run beside the app. A private repository builds and deploys its image. It has its own
   database, so the app's database keeps its two migration chains and never holds the
   service's tables. Its cloud resources stay in this repository's Terraform, which
   carries their names only and never what the code does. Another service needs its own
   ADR.
2. **What the app holds.** The pages, a thin layer that forwards their requests, the
   access check, people's saved keys and sign-ins, the balance, and GitHub access. Until it
   has a service address, it also holds the Loop settings an owner saves for a workflow or a
   lane, and hands them over once it has one
   ([ADR-0110](adr-0110-staged-loop-settings.md)). Before
   a job starts, the service asks the app, which runs its usual launch check
   ([ADR-0046](adr-0046-prepaid-launch-gate.md)). The app then hands over only what that
   one job may use.
3. **App to service.** Each call carries the app's Google identity and a short-lived
   claim signed by the app. The claim names the person looking, the workflows it is about,
   all of one owner, that owner, and whether that person may act. The service holds only
   the public key, so it cannot make a claim. The one call with no person behind it, a
   [run-ended event](adr-0093-workflow-run-ended-event.md), carries the Batch worker's Google
   identity and no claim.
4. **Service to app.** Each call carries a Google identity. Internal routes accept only
   the accounts of the service and its jobs. No shared token is used in either direction.
5. **The record format is public.** The app's pages read it, so this repository keeps a
   copy of its definition for each version it accepts. Each side accepts the current
   version and the previous one. The format holds nothing about how the service works.
6. **Separate releases.** Neither release waits for the other. The app's own release path
   ([ADR-0028](adr-0028-deploys-ship-on-a-release.md)) does not change.
7. **Deletion.** Deleting a workflow or an account in the app also deletes what the
   service holds for it: its jobs are told to stop at once and the rest goes 30 days later
   ([ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md)).
8. **Without the service.** A copy of the app with no service address hides refinement runs/rounds,
   `On`, `Refine`, `Start a refinement`, `Event log`, `Master & rounds`, and `Custom models`. Since
   STA-1775 and STA-1777 ([ADR-0110](adr-0110-staged-loop-settings.md)), workflow, lane, and
   standalone `/tasks/workflows/{id}/settings` pages let owners stage Loop settings (over
   `web/src/data/loop-settings-defaults.json`), lane `Grouping` on level 2, `Target` repository
   links, credentials, and `Database` connections before refinement is switched on, and hand staged
   settings over once the service address is configured (with inline/alert `staged_left` Clear
   actions). Shared readers remain strictly read-only with no controls, model catalog,
   `/staged-settings`, or `/credentials` calls. The authenticated `GET /refinement/status` reports
   whether the app has a service address, without calling the
   service. Evaluations → Refinements and Evals read it before their lists: when false they show
   `"Refinement is not switched on yet."` and start no list read or live subscription. A status
   read refused with 401 or 403 shows an access message; other failures offer Retry. The last
   answer stays in force while the status is read again and when that read fails: a loaded list and
   its live subscription stay mounted under the Retry alert, until an answer of off or a refusal
   removes them. An address does not establish service reachability.
9. **One download.** A workflow's owner can export the workflow, the service's part
   included, as one zip (STA-1417); since STA-1772 it omits covered `live/` raw step
   batches when an ended run's `run.json` and saved `atif/` match `last_batch`, while
   keeping `live/` for open, unsaved, `without_atif` and newer-batch sessions. The app
   asks for that part with the call of decision 3 and stores none of it. When the
   service gives no answer there is no download, since a zip without its part would look
   whole. What the admins keep of the workflow's refinement jobs
   ([ADR-0099](adr-0099-refinement-sessions-kept-for-the-admins.md)) is not in it, and
   is deleted with the workflow.

## Alternatives

- **Build it into the app through `.hosted/`,** as ADR-0062 does for other private code.
  Its changes would then ship only with the app's releases, and its long work would share
  the app's processes.
- **A shared token between the two,** as the gateway's internal routes use today. Whoever
  holds it can speak for any person.

## Consequences

- A change to the record format reaches the reader first, then the writer.
- The app checks a Google identity on an incoming call since
  [ADR-0092](adr-0092-refinement-job-admission.md).
- Public files, pull requests and logs describe only the app's side.
- To start jobs, the service holds Google's Batch job role, which exists only for the whole
  project. The service could therefore cancel the app's own jobs. We accept that: only the
  service runs as that account, and a second project would need its own network and quota.
- All jobs run as one account and work on files an agent wrote, so that account reaches no
  stored data. A job proves to the service which job its machine runs, and gets access that is
  its own and reaches its owner's rows and its run's files. The service
  itself can open every person's data, and opens only that of the owner the app's claim names.
