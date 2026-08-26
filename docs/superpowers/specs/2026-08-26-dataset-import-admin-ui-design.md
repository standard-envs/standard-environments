# Dataset Import Admin UI Design

## Context

Ticket 117 adds catalog-backed, Temporal-orchestrated dataset publication, but
the backend control plane alone does not complete the operator workflow. An
administrator must be able to discover catalog entries, start a publication,
observe its durable progress, cancel an active publication, and follow a
successful publication into the benchmark browser without using the CLI.

This UI ships in PR #88 with the ticket 117 backend. PR #89 remains a separate
correction to the existing benchmark browsing hierarchy.

## Goals

- Put dataset import controls inside Settings so the top-level navigation does
  not grow another tab.
- Make the entire import surface visible and reachable only to administrators.
- Require an explicit catalog sync before catalog changes appear in the
  control plane; opening Settings must never mutate server state.
- Let an administrator start one runnable catalog definition and observe the
  resulting durable Temporal-backed run.
- Show blockers, lifecycle stage, failure information, publication metrics,
  replay verification, and the resulting benchmark link.
- Complete durable cancellation end to end rather than presenting a button
  that merely hides a running job in the browser.

## Non-goals

- Editing catalog definitions or published datasets.
- Uploading a dataset from the browser. Source bytes stay on beast and the
  server-side catalog remains authoritative.
- Scheduling, bulk import, retry policy controls, or automatic catalog sync.
- Replacing the public Benchmarks UI. The successful-run link enters that
  existing reader-facing surface.
- Adding a second role-specific route tree or a new top-level navigation item.

## Information Architecture and Authorization

The existing `/settings` route remains the only top-level destination. Its
header gains a compact section selector:

- `Credentials` is the default and remains available to every authenticated
  identity.
- `Dataset imports` appears only when `capabilities.isAdmin` is true.

The selected section is encoded as `/settings?section=dataset-imports` so the
view can be linked, refreshed, and navigated with browser history. A non-admin
who crafts that URL sees the existing not-available treatment and the client
does not issue any dataset-pipeline request. This client guard is an
affordance boundary; the API continues to enforce `Admin` on every mutation.

Read endpoints may remain authenticated rather than admin-only at the API
layer, but the Settings surface does not fetch them for a non-admin. This keeps
the UI rule exact without weakening the server's mutation boundary.

## Page Design

The dataset-import section uses the existing Settings header, width, panel,
typography, buttons, chips, and error treatments.

The first panel is the catalog control:

- `Sync catalog` is an explicit administrator action.
- While syncing, the button is disabled and communicates progress.
- A successful result shows active and blocked counts plus abbreviated catalog
  and converter commit identities.
- A checkout refusal or API error is rendered inline and preserves the last
  successfully loaded definitions.

The definitions panel is a paged table ordered by catalog dataset ID and
manifest path. Each row shows:

- catalog dataset ID and family;
- readiness and active task count;
- source revision and adapter version;
- blocker reasons, when present;
- `Import dataset`, enabled only when the definition is runnable and no start
  mutation for that definition is pending.

Blocked rows remain visible. Hiding them would remove the information an
operator needs to repair the source. A server-side 409 remains authoritative
if readiness changes between render and click.

The recent-runs panel is ordered newest first and shows:

- dataset identity resolved from the definition list;
- status and current stage;
- request time and requester;
- task/failure totals, byte counts, dedup ratio, and timings as they become
  available;
- manifest digest and replay verification;
- an inline error code for failed runs;
- a link to `/benchmarks/{publication_dataset_id}` after publication succeeds;
- `Cancel` while a run is dispatching, queued, or running.

The runs query polls every two seconds while any visible run is non-terminal.
Polling stops when all visible runs are succeeded, failed, or cancelled. A
start, cancellation, or catalog sync invalidates the relevant queries
immediately rather than waiting for the next interval.

## Web Data Boundary

A focused `dataset-pipeline-client.ts` owns the wire schemas and HTTP calls:

- `GET /dataset-pipelines`
- `GET /dataset-pipelines/runs`
- `POST /dataset-pipelines/sync`
- `POST /dataset-pipelines/{definition_id}/runs`
- `POST /dataset-pipelines/runs/{run_id}/cancel`

Zod schemas reject malformed pipeline definitions, runs, sync reports, and
page envelopes at the client boundary. The client sends the same development
identity header as the rest of the app and converts structured FastAPI errors
into readable mutation failures without exposing host paths.

TanStack Query hooks own caching, polling, invalidation, and mutation state.
The Settings component owns only section selection and the administrator
guard. The dataset-import surface owns presentation and maps durable server
state to controls; it does not invent run state locally.

## Durable Cancellation

Cancellation is an idempotent intent, not an immediate terminal claim.

1. `POST /dataset-pipelines/runs/{run_id}/cancel` loads the active run and
   refuses missing or already terminal runs with stable HTTP errors.
2. The API persists `status=cancel_requested` before asking Temporal to cancel
   the deterministic workflow ID. This makes a process crash visible instead
   of losing the operator's intent.
3. Repeating the endpoint for a `cancel_requested` run reissues the same
   Temporal cancellation request and remains safe.
4. The dataset workflow catches cancellation, runs a bounded cancellation
   finalizer, records `status=cancelled`, `stage=complete`, and `finished_at`,
   then preserves Temporal's cancelled outcome. The finalizer retains the
   staging envelope as evidence; ticket 124 remains the sole owner of envelope
   reclamation and this path never introduces recursive deletion.
5. If dispatching cancellation fails, the row remains `cancel_requested` with
   a stable cancellation-dispatch error. The UI shows the error and allows the
   administrator to retry the same intent.

Cancellation never rolls back an already committed publication. If the
workflow has reached a terminal database state, the API reports that terminal
state instead of pretending cancellation changed it.

## Error and Concurrency Behavior

- Catalog sync errors do not clear the last successful definition page.
- Starting a blocked definition renders its server-provided blocker list.
- Duplicate button clicks are suppressed while the mutation is pending; the
  server remains the authority for races across browsers.
- A run that advances between list fetch and cancellation returns its durable
  terminal state and the UI refreshes rather than fabricating an error state.
- Missing definition metadata in an old run is rendered by definition UUID so
  retained run history remains readable after a catalog entry becomes
  inactive.
- The page renders partial metrics as unavailable markers; zero remains a real
  value and is never treated as missing.

## Testing

Backend tests cover deterministic definition ordering, cancellation
authorization, missing and terminal runs, idempotent cancel requests,
Temporal-dispatch failure, workflow cancellation cleanup, and the final
cancelled projection.

Client tests cover every wire schema, URL, method, identity header, structured
error, and cancellation response. Hook tests cover invalidation and the rule
that polling runs only while a non-terminal import is visible.

Component tests cover:

- the section selector appearing only for admins;
- a crafted dataset-import section producing no API calls for non-admins;
- explicit sync rather than sync-on-open;
- runnable and blocked definition rows;
- import pending, success, conflict, and error states;
- live run stages, zero-valued metrics, failures, replay verification, and
  published benchmark links;
- cancel pending, retry, and terminal transitions.

The final verification runs ticket-focused Python tests, the complete web unit
suite, TypeScript, ESLint, Ruff, formatting, mypy, generated OpenAPI checks,
and a production-shaped browser/API pass against one fixture dataset.

## Integration Boundary

All backend and frontend changes land in PR #88. The public benchmark hierarchy
work in PR #89 can merge independently; if it lands first, PR #88 is rebased
and the successful-publication link continues to target the stable
`/benchmarks/{dataset_id}` route.
