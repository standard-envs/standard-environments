---
type: architecture
title: "UI Lab and Workbench Console Architecture"
description: "Frontend architecture for task authoring, bundle inspection, catalog administration, and live trajectory streaming."
resource: "web/src/app/(app)/tasks/[id]/inspect/hero-task-inspector-view.tsx"
tags:
  - architecture
  - frontend
  - ui-lab
  - nextjs
  - workbench
  - sse-streaming
timestamp: "2026-10-02T20:00:48Z"
status: stable
sources:
  - ".notes/planning/131-authoring-ui-spec.md"
  - ".notes/planning/117-dataset-import-admin-ui-design.md"
  - ".notes/tickets/functional/137-streaming-everywhere.md"
  - ".notes/acceptance/p1-118-ticket113/README.md"
  - resource: "packages/ge-core/src/ge_core/live_trajectory.py"
verified:
  by: "store-nothing"
  at: "2026-10-02T20:00:48Z"
  method: "Store nothing, layer 4 (SN-U9, 2026-10-02): routers/tasks.py only dropped the bundle_root argument to submit_task_job; re-read the task console sections, nothing this note documents changed. Attestation only."
  details: "Earlier: Store nothing, layer 3 (SN-U7, 2026-10-02): new paragraph says stored .ge-live control files are read under LIVE_CONTROL_CAPS and parsed by parse_authoritative, parse_step_records and steps_of without a directory. Read against live_trajectory.py and trial_stream.py. Earlier: Store nothing, layer 2 (SN-U4, 2026-10-02): the task bundle inspector paragraph says the manifest is read with get_prefix one byte past MAX_MANIFEST_BYTES, so no whole-object read; read against services/task_tree.py. Earlier: PR 577 sixteenth review round (2026-10-01): Submit is hidden on every version of the owner's private task (ownsPrivately), Edit only on the current one (editsPrivately), read against tasks/[id]/workbench.tsx. Earlier: PR 577 review round (2026-10-01): corrected the Submit claim; the owner's current private version shows Edit in place of Submit, read against tasks/[id]/workbench.tsx editsPrivately. Earlier: PR 577 second review round (2026-09-30): My tasks refetches its benchmark list after a create and shows Retry on a failed load; Edit invalidates the draft list; read against tasks/page.tsx and tasks/[id]/workbench.tsx. Earlier: PR 577 review round (2026-09-30): Edit requires the workspace can_edit (authoring-client carries it); the draft action waits for its base task; read against tasks/[id]/workbench.tsx and tasks/drafts/[id]/workbench.tsx. Earlier: Custom benchmarks, layer 3 benchmark pages (2026-09-30): a saved private version is draft (layer 1 review fix); its task page now offers Edit in place of Submit (editsPrivately), read against tasks/[id]/workbench.tsx.py open_submission; re-read against tasks/page.tsx (Create custom benchmark, My benchmarks), tasks/[id]/workbench.tsx (Edit) and tasks/drafts/[id]/workbench.tsx (Save version keyed on the draft's base task). Earlier: Custom benchmarks, layer 3 benchmark pages (2026-09-30): re-read against tasks/page.tsx (Create custom benchmark, My benchmarks), tasks/[id]/workbench.tsx (Edit) and tasks/drafts/[id]/workbench.tsx (Save version keyed on the draft's base task). Earlier: PR 576 third review round (2026-09-30): the Forks list reads by lineage and shows Retry on failure; read against tasks/page.tsx. Earlier: Custom benchmarks, layer 2 fork UI (2026-09-30): re-read against benchmark-detail.tsx (row Fork, Fork selected), fork-dialog.tsx and tasks/page.tsx (no Fork, a Forks list). Earlier: PR 576 third review round (2026-09-30): routers/tasks.py gains the forked lineage filter, read against the router and test_my_forks_list_by_lineage_whatever_their_visibility. Earlier: Invite friends (2026-09-25): read against routers/tasks.py, routers/authoring.py and authoring_schemas.py; the three lane tests in test_credentials, test_draft_gate_api and test_app_selection_mutation fail before and pass after. Earlier: Controlled taxonomy (2026-09-22): task routes now apply the same bounded canonical taxonomy projection used by dataset reads; task visibility and bundle file inspection behavior remain unchanged. Re-read routers/tasks.py and task_reads.py; focused API reads and the full 1,799-test web suite pass. Earlier: Ticket 450 (2026-09-22, controller): the stream-contract bullet now names the `reset` event (448) and the relay-only `restart` field ticket 450 adds to `LiveStepBatch`, marking a dead retry's boundary object; the console's own `step`/`reset` handling is unchanged; re-read against hooks.ts and live_trajectory.py. Earlier: ticket 445 second half: the stream-contract and Logs-tab bullets now say the batch lanes' steps and log tail are read from the lane's bucket, not pulled by the worker; the events the console receives are unchanged; re-read against routers/trials.py relay_events. Earlier: 414 layer 4: transcript viewer rebuilt from the approved prototype (one row per tool call with wrench, brain, person, document and speech marks; results inline; sticky turn headers with the live dot; follow-and-jump; steps merged and sorted by step_id; lane/phase/tier strip; attempt-failure and terminal-error strip; streaming job logs); browser-side codex/grok projectors deleted; the tail stamps arrival time on steps; web type-check, eslint, vitest 1636 green; ge-core tail, publisher and VM suites green; then as before: Published task file preview verified with focused API visibility/content tests, the complete 1,381-test Vitest suite, TypeScript, and ESLint. The index collects every manifest page; each click reads one bounded, digest-verified UTF-8 layer blob. No cloud deployment claimed."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/agent-roster.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/architectures/conversion-import-boundary.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/task-toml.md"
supersedes:
  - ".notes/planning/131-authoring-ui-spec.md"
covers:
  - "services/api/src/ge_api/services/task_tree.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "web/src/app/(app)/tasks/[[]id]/inspect/hero-task-inspector-view.tsx"
  - "web/src/app/(app)/tasks/[[]id]/inspect/hero-task-inspector-view.module.css"
  - "web/src/components/file-tree.tsx"
---

# UI Lab and Workbench Console Architecture

## Frontend Overview and Stack

Workspace headers and diagnostic copy omit internal SPEC references; the benchmark index is titled “Benchmark Library”.

The user interface of `general-environments` (`web/`) is built on Next.js (App Router), React 19, Tailwind CSS, and Server-Sent Events (SSE). It provides a cohesive suite of interactive engineering consoles designed for task authoring, benchmark exploration, real-time agent observability, and catalog administration.

```
+-----------------------------------------------------------------------------+
|                          GENERAL ENVIRONMENTS UI LAB                        |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Task Authoring Workbench  |  | App & Base Selector (Ticket 113)       |  |
|  | - Live TOML projection    |  | - Verified platform catalog browser    |  |
|  | - Natural language prompt |  | - Auto-rewrite task.toml to composed   |  |
|  | - In-browser AST validator|  |   images: ge-composed:<sha256>         |  |
|  +---------------------------+  +----------------------------------------+  |
|                                                                             |
|  +---------------------------+  +----------------------------------------+  |
|  | Live Trajectory Streamer  |  | Dataset Catalog Admin Console (117)    |  |
|  | - Multi-agent SSE feed    |  | - Beast-native import dashboard        |  |
|  | - Tool call inspections   |  | - Temporal workflow inspection         |  |
|  | - Real-time reward scoring|  | - Private MCP app promotion gates      |  |
|  +---------------------------+  +----------------------------------------+  |
+-----------------------------------------------------------------------------+
```

## Primary UI Lab Consoles

### 1. Task Authoring Workbench (Ticket 131)
The Task Authoring Workbench (`web/src/app/(app)/tasks/`) provides a full visual authoring environment for Harbor evaluation tasks:
- **Bi-Directional TOML Projection**: Changes in UI form controls (memory limits, timeouts, artifact arrays) reflect immediately in an embedded code editor projection of `task.toml`.
- **Markdown Prompt Editor**: Dedicated editing surface for `instruction.md` with preview and variable injection hints.
- **Client-Side Schema Validation**: Validates syntax, required sections (`[task]`, `[environment]`, `[verifier]`), and link references before saving drafts.
- **Fork lineage filter**: `GET /tasks?forked=true` returns only tasks with a `forked_from_digest` (`false` excludes them), so a list of forks follows lineage and keeps a fork its author later shared.

### 2. App & Base Selection Interface (Ticket 113 / 133)
Allows benchmark engineers to select certified software bases (e.g., Python 3.12, Node 20, Ubuntu 24.04) and compose them with reviewed catalog applications (e.g., SQLite tools, PostgreSQL client, browser automation servers):
- **Deterministic Image Rewriting**: When an app bundle is selected, the workbench computes the resulting OCI image digest and updates `task.toml` to reference `ge-composed:<digest>`.
- **Capability Matrix Filtering**: Disables incompatible tool combinations based on target agent architecture.

### 3. Dataset Catalog Admin Console (Ticket 117)
Enables administrators to inspect, manage, and promote benchmark datasets:
- **Conversion Monitor**: Visualizes running Temporal dataset conversion workflows, error logs, and task extraction statistics.
- **Private MCP Promotion Gate**: Lists newly imported private MCP servers and provides approval buttons to promote them to the global public catalog.

### 4. Streaming Trajectory Console (Tickets 137, 414)
Provides real-time tool telemetry for active evaluation trials on every lane:
- **One stream contract**: the transcript viewer reads the trial stream (`/trials/{id}/stream`) whose steps were already folded into `.ge-live/` batches, by the worker on the docker lane and by the agent VM on the batch lanes, where the API reads them from the lane's bucket (ticket 445); the browser holds no projector of its own since 414 layer 4. Steps are merged and sorted by `step_id` (`mergeSteps`), so a late batch never lands above an earlier one, and the `state` event's `live_tier` says whether the rows are parsed or the raw floor. A `reset` event (448, a retried VM) clears the merged steps and cursor before the retry's own arrive (`hooks.ts`); ticket 450 adds a relay-only `restart` field to `LiveStepBatch` marking the boundary object a retry that dies before its own first step still gets, so the same `reset` still fires -- the console's `step`/`reset` contract and `hooks.ts` handling are unchanged.
- **One row per thing that happened** (principal, 2026-09-16, from an approved prototype): every tool call is its own line marked by a wrench, with the tool's name, what it was given (the command, or the arguments as key=value) and the result's status and size, its input and result one click away and a failing result in the error tone; thinking is one line marked by a brain; the user's request carries a person, system context a document, the agent's narration a speech mark, rendered as markdown. Nothing collapses behind a count. Raw-floor output renders inline, in sequence, never as a pane apart.
- **Turns and following**: turn headers stick while scrolling and the active turn carries the live dot; the view follows the tail while the trial runs until the reader scrolls up, and a pill returns them and counts what arrived meanwhile.
- **The strip**: status, lane, phase, parser tier, model, agent, wall time, tokens and cost (estimated while running) from data the stream and the job already carry; an error strip appears only when the trial carries an `attempt_failure` or the job a terminal error.
- **Time on steps**: the worker's tail stamps arrival time on steps whose log carried none, so each row shows how long it took.
- **Logs tab**: `GET /jobs/{id}/logs` is read every five seconds while the job runs and a log marked `streaming` shows a pulse; a batch lane answers `agent: pending` until the VM has pushed its first tail to the bucket, which is where the API reads it.

### 5. Published Task Bundle Inspector

The task inspector presents a collapsible manifest tree beside an on-demand text
preview. Selecting a file authorizes through the visible task, resolves the path
against its immutable layer manifest, and reads only that file's content-addressed
GCS object. The API caps previews at 2 MiB, verifies size and SHA-256, and accepts
UTF-8 text only; directories, binary files, missing blobs, and corrupt content
return explicit failures. No bucket listing or bundle materialization participates.
The manifest itself is read with `get_prefix` one byte past `MAX_MANIFEST_BYTES`, so an
oversized object (a legacy tarball digest included) is refused without being
transferred whole (SN-U4); the store needs no whole-object read for any of it.

A trial whose `.ge-live` control files exist only in a stored tree replays from them
the same way (SN-U7): each file is read under `LIVE_CONTROL_CAPS` through the
verifying reader, and `live_trajectory.parse_authoritative`, `parse_step_records` and
`steps_of` parse those bytes, so the stream and the artifact routes never materialise
a directory to read a run's steps.


### 6. Forks and custom benchmarks (2026-09-30)

Fork moved from My tasks to the benchmark tasks table: each row has Fork, and
"Fork selected (n)" sits with the selection controls. Both open one dialog that
forks only, adds to one of the caller's benchmarks, or creates one with a
prefilled taxonomy form (`okf/datasets/custom-benchmarks.md`). My tasks no longer
forks; it lists the caller's forks by lineage (`forked=true`), whatever their
visibility, and a failed forks load shows a Retry.

My tasks also lists the caller's custom benchmarks and has a "Create custom
benchmark" form; a create refetches that list, and a failed load shows a Retry. On the task workbench the owner's current private version (the
workspace's `can_edit`) shows Edit in place of Submit, which opens its successor draft; that draft's
run controls show "Save version" in place of Submit, with no gate or authored-run
precondition, and save the task's next private version. Until the base task has
loaded the slot shows a disabled "Checking…", so Submit never flashes on private
work. The saved version is `draft`, and no version of the owner's private task
offers Submit, superseded ones included, since private work is saved, not
reviewed; only the current one offers Edit.

## Gates on a lane-restricted deployment (2026-09-27)

On a deployment whose lane allowlist leaves out the runner's lane (the hosted VM allows only gcpbatch), `POST /tasks/{id}/gate` and `POST /drafts/{id}/gate` answer 409 with the allowlist reason (`lane_refused` for drafts), and a draft app selection that needs a new image build answers 409 `lane_refused`, instead of queuing docker jobs no worker there claims.
