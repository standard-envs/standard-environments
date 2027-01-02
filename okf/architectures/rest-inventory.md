---
type: architecture
title: "REST inventory"
description: "A generated list of every API operation, its kind, and the web data files that call it."
resource: "web/scripts/rest-inventory.mjs"
tags:
  - architecture
  - tooling
timestamp: "2026-11-23T14:35:00Z"
status: draft
sources:
  - resource: "web/scripts/rest-inventory.mjs"
  - resource: "web/scripts/rest-inventory.marks.json"
  - resource: "services/api/openapi.json"
  - resource: "services/api/scripts/export_openapi.py"
covers:
  - "web/scripts/rest-inventory.mjs"
  - "web/scripts/rest-inventory.marks.json"
  - "web/scripts/rest-inventory.test.mjs"
  - "web/rest-inventory.json"
---

`web/rest-inventory.json` holds one row per operation in `services/api/openapi.json`: method, path, tag, summary, kind, and the `web/src/data` files that call it. `pnpm rest-inventory` in `web/` rewrites it. `pnpm rest-inventory:check` in `web/` writes nothing and exits 1 when the committed file differs from a fresh run. The file carries no commit or time, so a rerun writes the same bytes.

## Kinds

The first rule that fits gives the kind.

1. A `routes` mark in `web/scripts/rest-inventory.marks.json` (key `METHOD /path`, value `[kind, why]`) gives its kind. A `tags` mark does the same for every operation with that tag; `blog` and `health` are `external`, routes outside the web's data layer. A mark's kind is `read`, `write`, `file-or-stream` or `external`; any other kind stops the generator.
2. An operation with no 2xx response is `unreviewed`.
3. A GET or HEAD with a 2xx response other than 204, none of which carries a JSON body (no content, a non-JSON type or an empty JSON schema), is `file-or-stream`.
4. Any other GET or HEAD, and a POST whose path ends in `/preview`, is a read: `page-read` when a data file calls it, else `api-read`.
5. Any other POST, PUT, PATCH or DELETE is `write`. Any other method is `unreviewed`.

A POST that only reads and does not end in `/preview` is labelled `write` until someone adds a `routes` mark. A mark that names a route no longer in the document is listed under `unusedMarks` and fails nothing.

## Call sites

The ranked reads at `/search/benchmarks` and `/search/tasks` are both
`api-read` with no web data call site. The
`search` root also makes the scanner list the relative `/search?q=…` in
`docs-client.ts` under `unresolved`. That helper prepends `/docs` at runtime.

The scan parses each non-test `.ts` and `.tsx` file under `web/src/data` (not a `__fixtures__` or `test-support` folder, or a `test`, `test-support` or `fixture` file, as in `x.test.ts` or `test-support.ts`) and takes every string or template literal that starts with `/`. A `${x}` reads as each string literal its type allows, such as the two branches of a conditional or a parameter typed `"cancel" | "pause"`, so one literal can read as several paths. Any other `${x}` reads as `{}`. The scan types each file by itself and follows no imports, so a type declared in another file reads as `{}`. A leading base URL (an identifier ending in `BASE_URL`, such as `${API_BASE_URL}`) is dropped, and everything from `?` on is ignored. A template that opens with any other expression, such as `${taskPath(id)}/open`, is not read. The literal reaches an operation when its path equals the operation's with each `{name}` read as `{}`.

When the call passes an object with a string `method:`, only operations with that method are reached. With none, every operation at the path is reached, so a file that only reads can appear on a PUT row. The search for that call stops at a function, so a path inside a callback does not take the `method:` of the call that receives the callback. A row's `files` says a data file names the route; it does not say which page loads that file. File names read with `/` on every platform.

The two plugin settings PUTs accept an optional service credential map (STA-1664). The map changes the request body and the card response. It adds no operation to the inventory.

A literal ending in a glued `${...}` (`/settings${path}`) reaches every operation at the path without it and every operation below it, so the routes a helper builds show their caller. The scan cannot tell which of them the helper calls, so such a file can sit on rows it never reaches.

`unresolved` lists the calls the scan cannot settle: each glued literal, and a literal with a path it can read as whose first segment is an API segment but which matches no operation. The scan reads the declared type, not what each caller passes, so a type wider than its callers use leaves a path here that nothing sends, such as `/datasets/{}/leaderboard/round-gap`. A route reached only through a path built elsewhere, such as `${base}/x`, can still have no `files` entry and read as `api-read`. An `unresolved` entry fails nothing by itself. It holds the call's source text, so editing that text changes the file and `--check` then asks for a regeneration.

`GET /datasets/{dataset_id}/leaderboard/snapshot` remains a `page-read` (STA-1841).
The scan also lists the call in `unresolved` because `dataset-client.ts` appends
the optional filter query as `snapshot${suffix}`.

`GET /settings/endpoints/{endpoint_id}` includes `web/src/data/client.ts` because saving a Studio model can look up its owner endpoint after the load returns. A page with a ready Zero feed makes no endpoint GET on open.

`POST /analyses/by-jobs` is a read (`routes` mark, STA-759): the web lists a jobs target's analyses with the job ids in the body, because a model row names more than a URL can carry. `web/src/data/analyses-client.ts` calls it. The browser batches concurrent job histories by viewer and query client in `analysis-history-loader.ts` (STA-1242).

`PATCH /tasks/{task_id}/visibility` is a write from `web/src/data/authoring-client.ts`. The fork owner sends `public_fork` to publish a version to signed-in readers and `private` to withdraw it.
The summaries for `POST /forks` and `POST /tasks/{task_id}/fork` include published forks as sources for private copies and drafts. Both operations remain writes.

`POST /agents/reprobe` includes `web/src/data/client.ts` for the roster's stale-endpoint refresh.

`POST /agents/harness-releases/{harness}/refresh` is a write from `web/src/data/client.ts` for an admin's release refresh.

STA-280 adds ten operations tagged `traces`. Since STA-284 (2026-12-04) `web/src/data/traces-client.ts` reads the four GET operations, so they are `page-read`; the six mutations stay `write`. The scan matches path literals regardless of method, so it also lists that file under `DELETE /trace-groups/{group_id}`, which the client never sends. STA-1244 (2026-12-23) adds `GET /trace-folders/{folder_id}/shares` (`page-read`), and the same file sends the folder's rename, delete, share and unshare. Since STA-284-DROP (2026-12-05) `web/src/data/traces-client.ts` also drives the five `/uploads` session routes (`POST /uploads`, `GET /uploads/{session_id}/targets`, `PUT /uploads/{session_id}/files/{ordinal}`, `POST /uploads/{session_id}/finalize`, `DELETE /uploads/{session_id}`), moving `GET /uploads/{session_id}/targets` from `api-read` to `page-read`. [Trace data model](trace-data.md)

STA-1585 (2026-12-24) adds `GET /tasks/{task_id}/start-env` (`page-read`), which `web/src/data/start-env-client.ts` reads for the task page's start.sh option.

Since STA-1421 (2026-12-23) `web/src/data/refinement-client.ts` reads
`GET /refinement/workflows/{workflow_id}/events`, so it is `page-read`.

STA-1243 (2026-12-22) adds `GET /workflows/{workflow_id}` (`api-read`) so `se workflow connect` can check the workflow key before saving the connection.

STA-1279 adds `GET /workflows/{workflow_id}/runs/{run_id}/files/{path}` (`file-or-stream`) for `se workflow pull`. The inventory lists `workflow-runs-client.ts` because its run-detail path ends in an expression; that client does not call this download route.

STA-1417 (2026-12-24) adds `GET /workflows/{workflow_id}/archive` (`file-or-stream`), called from `web/src/data/traces-client.ts` for a workflow's download.

STA-1779 (2026-12-28) adds `GET /workflows/{workflow_id}/runs/{run_id}/archive` (`file-or-stream`), called from `web/src/data/workflow-runs-client.ts` for a single run's download.

STA-1875 (2026-12-29) adds `GET /repo-sources/eval-tree` and `GET /repo-sources/eval-tree/file` (`page-read`); STA-1899 (2026-12-29) calls both from `web/src/data/repo-sources-client.ts` for `/tasks/eval-library/[taskId]`.

[ADR-0099](../adrs/adr-0099-refinement-sessions-kept-for-the-admins.md) (2026-12-25) adds three operations tagged `refinement-sessions`, all called from `web/src/data/refinement-sessions-client.ts`: `GET /refinement-sessions` (`page-read`), `PUT /refinement-sessions` (`write`) and `GET /refinement-sessions/runs/{run_id}/archive` (`file-or-stream`).

STA-1398 (2026-12-23) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/workflows/{workflow_id}/rounds/{round_id}` (`page-read`) and `POST /refinement/workflows/{workflow_id}/rounds/{round_id}/comments` (`write`).

The round GET describes the optional historical `round_repository` property in OpenAPI (STA-1641). [Trace data model](trace-data.md#routes-and-access)

STA-1394 (2026-12-23) adds three operations tagged `refinement`, all called from `web/src/data/refinement-client.ts`: `GET /refinement/evals` and `GET /refinement/evals/{eval_id}` (both `page-read`) and `POST /refinement/evals/{eval_id}/cancel` (`write`).

STA-1422 (2026-12-23) adds four `write` operations tagged `refinement`, called from the same file: `POST /refinement/workflows/{workflow_id}/rounds/{round_id}/revise`, `.../plan`, `.../approve` and `.../send`.

STA-1403 (2026-12-23) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/workflows/{workflow_id}/refinements` (`page-read`) and `POST` to the same address (`write`).

STA-1397 (2026-12-24) adds four operations tagged `refinement`, all called from `web/src/data/refinement-client.ts`: `GET /refinement/evals/{eval_id}/reasons`, `GET /refinement/evals/{eval_id}/tasks/{task}/files` and `GET /refinement/evals/{eval_id}/target` (`page-read`), and `POST /refinement/evals/{eval_id}/tasks/{task}/decision` (`write`).

STA-1442 (2026-12-24) adds one operation tagged `refinement`, called from `web/src/data/refinement-client.ts`: `GET /refinement/evals/{eval_id}/map` (`page-read`).

STA-1895 (2026-12-29) adds two operations tagged `refinement`, called from `web/src/data/refinement-client.ts` for the eval detail page. They are `GET /refinement/evals/{eval_id}/retry-form` (`page-read`) and `POST /refinement/evals/{eval_id}/retry` (`write`).
The form supplies the workflow and lane for the existing credentials read. The write accepts optional credential IDs by role.

STA-1886 (2026-12-29) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/evals/{eval_id}/build-form` (`page-read`) and `POST /refinement/evals/{eval_id}/build` (`write`).

STA-1871 (2026-12-29) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/eval-library` and `GET /refinement/eval-library/{task_id}` (`page-read`).

STA-2067 adds four GETs under `/refinement/eval-artifacts`, and STA-2073 calls the list,
manifest and file preview from `web/src/data/refinement-client.ts`, making those three
`page-read` while the gzip download stays `file-or-stream`.
STA-2084 adds three `write` POSTs there for plan saves, build saves and confirmed deletion.
STA-2093 calls those three POSTs from `web/src/data/refinement-client.ts` (`saveEvalPlanArtifact`, `saveEvalBuildArtifact`, `deleteEvalArtifact`).
STA-2092 adds one `write` POST there to upload a State Pack.
STA-2104 adds `POST /refinement/eval-artifacts/edd/{board_id}/save` as a `write`
called by `saveEddArtifact` in `web/src/data/refinement-client.ts`.
STA-2124 adds `POST /refinement/eval-artifacts/state-items/{item_id}/save` as a
`write` and adds the optional `include_sections` query to the saved-artifact list.
STA-2132 calls `POST /refinement/eval-artifacts/state-items/{item_id}/save` from
`web/src/data/state-items-client.ts` (`saveStateItems`).

STA-2133 adds four `write` POSTs under
`/refinement/eval-artifacts/state-packs/{pack_id}/uploads` for opening, targeting,
finalizing and cancelling a direct upload. The inventory covers the GE controls.
The client sends the file PUT to Cloud Storage.
STA-2135 calls all four from `web/src/data/state-pack-client.ts`.

STA-1897 (2026-12-29) adds `GET /refinement/eval-library/{source}/variation` as a `refinement` page read from `web/src/data/refinement-client.ts` (`page-read`).

STA-2071 (2027-01-01) adds ten operations tagged `refinement` under `/refinement/edd`. STA-2079 calls all ten from `web/src/data/edd-client.ts`, so the three GETs are `page-read` and the four mutations stay `write`. Three of the reads are POSTs that store nothing (`brief`, `validate`, `scaffold-preview`), so each has a `routes` mark, and the same call moves them to `page-read`.

STA-2089 adds three EDD writes under `/refinement/edd/boards/{board_id}`.
The inventory lists `edd-client.ts` for POST `repos/scan-repo`, POST `generate`
and DELETE `repos/{repo_id}` because the board helper appends a variable suffix.

STA-2072 (2027-01-01) adds seven Eval Planner operations tagged `refinement`: four reads
and three `write` routes. STA-2091 calls all seven from
`web/src/data/eval-planner-client.ts`, so the four reads are `page-read`.
STA-2095 adds trace search and three stateless preview POSTs as `api-read`,
plus scope, convert and checks as `write`. The preview marks are in
`web/scripts/rest-inventory.marks.json`.
STA-2098 calls all seven (`GET /refinement/eval-planner/traces` and POST
`/scope`, `/convert`, `/checks`, `/brief`, `/scaffold-preview` and
`/gym-preview` on `/refinement/eval-planner/plans/{plan_id}`) from
`web/src/data/eval-planner-client.ts`, so the trace search and the three
previews are `page-read` and scope, convert and checks stay `write`.
STA-2117 adds POST `/refinement/eval-planner/plans/{plan_id}/rescan` as a
`write` called by the same client. Creation from repositories uses the existing
POST `/refinement/eval-planner/plans` row.

STA-1898 (2026-12-29) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/evals/{eval_id}/resume-form` (`page-read`) and `POST /refinement/evals/{eval_id}/resume` (`write`). The form supplies the workflow and lane for the existing credentials read, and the write accepts optional credential IDs by role.

STA-1402 (2026-12-23) adds two more `write` operations tagged `refinement`, called from the same file: `POST /refinement/workflows/{workflow_id}/master` and `.../replan`.

STA-1441 (2026-12-23) adds two operations tagged `refinement`: `GET /refinement/workflows/{workflow_id}/credentials` (`page-read` since the settings page calls it, the same day) and `PUT /refinement/workflows/{workflow_id}/credentials/{role}` (`write`).

STA-1775 (2026-12-28) adds three operations tagged `refinement`: `GET /refinement/workflows/{workflow_id}/staged-settings` (`page-read` since STA-1777 calls it from `web/src/data/refinement-client.ts`, with optional `lane` or `all_lanes=true`), `PUT /refinement/workflows/{workflow_id}/staged-settings/{name}` (`write`) and `POST /refinement/workflows/{workflow_id}/staged-settings/handoff` (`write`), all called from `web/src/data/refinement-client.ts`.

STA-1401 (2026-12-23) adds three operations tagged `refinement`, called from `web/src/data/refinement-client.ts`: `GET /refinement/workflows/{workflow_id}/rounds/{round_id}/pull-request` (`page-read` since the plan page reads it, the same day), `GET .../patch` (`file-or-stream`) and `POST .../pull-request/retry` (`write`).

STA-1399 (2026-12-24) adds two operations tagged `refinement`, both called from `web/src/data/refinement-client.ts`: `GET /refinement/workflows/{workflow_id}/rounds/{round_id}/eval-form` (`page-read`) and `POST /refinement/workflows/{workflow_id}/rounds/{round_id}/evals` (`write`).

STA-2130 (2027-01-01) adds `PUT /refinement/workflows/{workflow_id}/runs/{run_id}/eval-inputs` (`write`, tagged `refinement`) to bind or clear a verified sanitized State Pack on an ended workflow run, and extends the existing eval-form and eval-start schemas with optional saved `eval_plan_id` support.

STA-1887 adds `POST /refinement/workflows/{workflow_id}/rounds/{round_id}/team-check`
under `refinement`. The route mark classifies the draft check as a read, and
`web/src/data/refinement-client.ts` calls it, giving it the `page-read` kind.

STA-1417 (2026-12-24) adds two operations tagged `workflows`: `GET /workflows/kept` (`api-read`) and `DELETE /workflows/{workflow_id}/kept` (`write`).

STA-1139 (2026-12-22) adds two `write` operations tagged `workflows`, `POST /workflows/{workflow_id}/batches` and `POST /workflows/{workflow_id}/end`. STA-1209 (2026-12-22) adds three read operations tagged `workflows`: `GET /workflows/{workflow_id}/runs` (`api-read`), `GET /workflows/{workflow_id}/runs/{run_id}` (`page-read`), and `GET /workflows/{workflow_id}/sessions/{session_id}/stream` (`file-or-stream`). STA-1214 (2026-12-22) calls `GET /workflows/{workflow_id}/runs/{run_id}` and `GET /workflows/{workflow_id}/sessions/{session_id}/stream` from `web/src/data/workflow-runs-client.ts`. STA-1143 (2026-12-22) calls `GET /workflows/{workflow_id}/runs` and `POST /workflows/{workflow_id}/end` from the same file, for the runs list and End run, moving `GET /workflows/{workflow_id}/runs` from `api-read` to `page-read`. STA-1419 (2026-12-22) adds `PUT` and `DELETE /workflows/{workflow_id}/repository` (`write`), called from the same file, and `GET /repo-sources/{source_id}/tree` (`page-read`), called from `web/src/data/repo-sources-client.ts`. STA-1380 (2026-12-22) adds three `api-read` operations tagged `refinement`: `GET /refinement/workflows`, `GET /refinement/workflows/{workflow_id}` and `GET /refinement/workflows/{workflow_id}/events`, which no page calls yet. [Trace data model](trace-data.md) STA-1393 (2026-12-23) calls the first two from `web/src/data/refinement-client.ts`, making them `page-read`, and adds `POST /refinement/workflows/{workflow_id}/switch` and `POST /refinement/workflows/{workflow_id}/settings/{name}` (`write`), called from the same file. STA-1396 (2026-12-23) adds `GET /refinement/workflows/{workflow_id}/settings` (`page-read`), called from the same file. STA-1440 (2026-12-23) adds `POST /refinement/workflows/{workflow_id}/refine`, `POST /refinement/workflows/{workflow_id}/mark` and `POST /refinement/workflows/{workflow_id}/rounds/{round_id}/build/retry` (`write`), called from the same file. STA-1421 (2026-12-23) makes `GET /refinement/workflows/{workflow_id}/events` the app's own event log; it stays `api-read` until a page calls it. STA-1431 (2026-12-23) adds `GET` (`api-read`), `PUT` and `DELETE` (`write`) on `/refinement/workflows/{workflow_id}/database`, which no page called yet; since 2026-12-24 a workflow's and a lane's settings pages call all three from `web/src/data/refinement-client.ts`, so the `GET` is `page-read`.

STA-1611 (2026-12-25) adds `GET /workflows/{workflow_id}/lanes`, tagged `workflows`: `page-read` because `web/src/data/workflow-runs-client.ts` calls it, though no page uses it yet.

STA-1755 (2026-12-28) adds `DELETE /workflows/{workflow_id}/lanes`, tagged `workflows`: `write`. STA-1760 (2026-12-28) calls it from `web/src/data/workflow-runs-client.ts`, so the operation lists that file.

STA-1637 adds an optional `lane` to both repository writes, explicit lane links to
the trace-folder detail read, and an optional numeric repository ID to the eval decision
request. The [trace data model](trace-data.md) describes the request and response fields.

STA-473 (2026-12-05) adds seven operations tagged `mcp-catalog`; since STA-475 (2026-12-07) `web/src/data/mcp-catalog-client.ts` calls the six read routes, so the list, detail and tree reads are `page-read`, the file and archive reads stay `file-or-stream` with `files` listed, and the admin push `POST /mcp-catalog/servers` stays `write` with empty `files`. [MCP server catalogue](mcp-catalog.md)

STA-65 (2026-12-07) adds eight operations tagged `organizations`: two reads and six `write`. STA-830 (2026-12-12) adds a seventh write, `POST /organizations/invitations/{invitation_id}/decline`; STA-1061 slice 1.12 (2026-12-23) removed all but `GET /organizations`. In the web app (STA-1061 slice 1.4), `web/src/data/organizations-client.ts` now calls only `GET /organizations` (`page-read`, used by Evaluations via `useBillingOrganizations`), while the Settings Organizations panel and its member/invitation/admin client helpers are removed. [Billing organizations](organizations.md) STA-1061 slice 1.7 (2026-12-23) removed the nine `/admin/compute-usage` operations. [Compute usage](compute-usage-metering.md)

STA-1061 slice 1.7 (2026-12-23) removed the five operations tagged `charges`: `GET /charges`, `GET /charges/runs`, `GET /charges/in-flight`, `GET /organizations/{organization_id}/charges` and `GET /organizations/{organization_id}/balance`. [Compute usage](compute-usage-metering.md#what-accounts-are-charged-sta-65)

STA-1061 slice 1.12 (2026-12-23) removed the six `/admin/people` operations tagged `admin`: the account list, the four on pending invitations and the role change. [People directory](zero-display-sync.md#people-directory)

STA-937 added two Stripe Checkout writes under `organizations`: `POST /organizations/{organization_id}/billing/checkout` and `POST /organizations/{organization_id}/billing/checkout/{session_id}/confirm`. STA-1061 slice 1.5 (2026-12-23) removed both, so neither is in `services/api/openapi.json` or `web/rest-inventory.json`. [Billing organizations](organizations.md#stripe-checkout-sta-937)

STA-775 adds `GET /tasks/{task_id}/archive` under `tasks`. The gzip response is
`file-or-stream`, with `web/src/data/dataset-client.ts` listed for the task page's
download link. [Task bundle downloads](task-bundle-downloads.md)

STA-958 adds HTTP 402 to paid file and archive GETs across tasks, harnesses, MCP, trials
and Task QA. The task detail response retains `bundle_url` as a nullable field and returns
null. [Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

FORK-B-POLICY (2026-12-18) adds HTTP 402 to `POST /forks`,
`POST /tasks/{task_id}/fork`, `POST /drafts/{draft_id}/versions` and
`POST /review/submissions/{submission_id}/decision` for an amount-free
fork-creation policy refusal. Their rows keep the same kinds; the review
decision row stays a `write` with no `files`. On the REST lane, that decision
answers 402 when approving seals a legacy fork draft that stored no
organization and the bound policy refuses, naming the contributor's fork rather
than the reviewer. The Task QA runtime tool route also documents 402 for a
refused builder tool call.
[CLI task fork roundtrip](../adrs/adr-0031-cli-task-fork-roundtrip.md)

STA-852 adds four owner-scoped Settings operations for saved Tailscale keys.
The web client reads the names and IDs when a network control opens. Creating,
replacing and removing a key use POST, PUT and DELETE. The gateway's private
stream is internal and does not appear in the public API inventory.

STA-919 adds GET /custom-benchmarks/{benchmark_id}/analyze/owned-run-groups.
The inventory lists it as a page-read called by web/src/data/analyze-run-ownership.ts.
It reads one benchmark's caller-owned group IDs when the replica cannot answer.

STA-463-EARLYMINT (2026-12-16) adds `user_id`, `role` and `can_review` to the response of
`POST /sync/token`, so its schema's values now include booleans. Its row stays a `write` with no
`files`: its callers, `ZeroReadProvider` (`web/src/lib/zero-reads.tsx`) and the verified layout's
early-mint script (`web/src/lib/early-mint.ts`), are outside `web/src/data`. [ADR-0057](../adrs/adr-0057-document-start-token-mint.md)

STA-1070 marks `POST /tasks/team-plans` as a read. It takes versions, lineup
choices and an optional judge in the request body. The caller in `web/src/data/team-plans-client.ts`
makes it a page read.

STA-1070 added `GET /runs/imported/{task_id}`, the owner’s imported attempts across
versions. STA-1077 moved them onto run rows and retired the route in STA-1077D
(2026-12-22), so it is no longer in `services/api/openapi.json` or `web/rest-inventory.json`.

STA-1132-A adds `GET /task-qa/benchmarks/{benchmark_id}/evidence-groups` for
Stage 1 comparison group metadata. The inventory classifies it as `page-read`
attributed to `web/src/data/task-qa-client.ts` because `qaRequest` uses the glued
literal `/task-qa${path}`, which matches every operation under `/task-qa` even
before the web picker calls this route directly.

STA-1132-A2 adds `POST /task-qa/benchmarks/{benchmark_id}/evidence-selection`
and marks it `read` in `web/scripts/rest-inventory.marks.json` (matching
`analyze-context`), because `QaEvidenceFilter` carries task and model arrays in
the body. Like `evidence-groups`, the inventory classifies it as `page-read`
attributed to `web/src/data/task-qa-client.ts` via `qaRequest`'s glued literal.

STA-1631 adds `POST /refinement/workflows/{workflow_id}/models`. The inventory
classifies it as a `write`, called from `web/src/data/refinement-client.ts` (`saveRefinementModel`, STA-1633).

STA-1641 adds `GET /refinement/refinements`. The inventory classifies it as a
`page-read` once the Refinements page calls it through `web/src/data/refinement-cards-client.ts` (STA-1651).

STA-1778 adds `GET /refinement/databases` (tagged `refinement`, ungated on `app_owned_router`) for
`Settings → Databases`, classified as `page-read` and called from `web/src/data/refinement-client.ts`
(`fetchOwnedWorkflowDatabases`).

STA-1909 adds `POST /refinement/workflows/{workflow_id}/database` (`write`, tagged
`refinement`) to copy a connection. Both forms use `web/src/data/refinement-client.ts`
for this action and the owner list.

STA-1774 adds `GET /refinement/status`; the inventory classifies it as a `page-read`
called by `web/src/data/refinement-status-client.ts`.

STA-1944 adds `GET /refinement/workflows/{workflow_id}/refinement-logs` (tagged
`refinement`). The inventory lists it as a `page-read` called by
`web/src/data/refinement-client.ts`.

## Drift

`--check` fails when the committed file differs from a fresh run, and stops with an error before comparing when a mark names an unknown kind. A new route fails nothing by itself. Regenerating writes its row, `unreviewed` when no rule covers it.

`web/scripts/rest-inventory.test.mjs` runs the check on the repo and names `services/api/openapi.json`, so the pre-push hook selects it when that file changes (`web_readers` in `scripts/run_touched_tests.py`). It also runs the command from a copy through a symlink the test creates, so the result does not depend on `TMPDIR`, and expects exit status 1 on a stale file: the entry guard compares real paths, because a plain path comparison skipped the check there and exited 0, and it skips an `argv[1]` that names no file, so importing the module under `node -e` with extra arguments neither throws nor runs the command, which the test checks by its empty output and exit status 0. `make contracts-openapi` fails a push that changes `services/api/` or `packages/` without regenerating the document (`contract_targets` in the same script). A push that changes `web/` runs this test too: it opens files itself (it imports `node:fs`), so the narrow `vitest related` run always includes it (`web_file_openers` in the same script), and the full web suite, which `web/vitest.config.mts` extends to `scripts/**/*.test.mjs`, includes it when that runs instead ([pre-push reviews](../runbooks/pre-push-reviews.md) says when). All of these run only in the pre-push gate, so a `--no-verify` push skips them.

No lint rule reads the inventory yet.

STA-1574 (2026-12-24) adds `GET /tasks/{task_id}/start-sheet` (`api-read`, no web reader yet)
and `POST /bundles/start-sheet`, which a `routes` mark labels a read because it stores
nothing.
