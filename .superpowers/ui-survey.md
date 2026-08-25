# UI survey — dataset → task browsing surface

Read-only survey of what exists today, taken on branch `feat/ui-task-browser`
(base `723555c`). Every path is repo-relative to the worktree root.

## 1. The web app as it stands

### Route tree

`web/src/app/(app)/` — one route tree, no role segments. `web/src/lib/nav.ts`
holds the nav table and a `visible(identity, capabilities)` predicate per entry;
`web/src/components/route-stub.tsx` reads the *same* table so "shown in nav" and
"reachable by URL" cannot drift.

| Route | File | State |
|---|---|---|
| `/tasks` | `tasks/page.tsx` (257 ln) | Real. Paginated table off `GET /tasks`, fork affordance. |
| `/tasks/[id]` | `tasks/[id]/workbench.tsx` (439 ln) | Real. Contributor workbench: module host, agent selector, run/cancel, gate footer. |
| `/tasks/drafts/[id]` | `tasks/drafts/[id]/workbench.tsx` | Real. Draft authoring (file tree, criteria, apps). |
| `/tasks/drafts/[id]/compare` | `compare/surface.tsx` | Real. Fork comparison. |
| `/bench`, `/bench/[trial]` | `bench/*` | Real, but fed by *bundled static JSON* (`src/data/real/`), not the API. |
| `/trials/[id]` | `trials/[id]/trial-review.tsx` | Real. |
| `/review` | `review/page.tsx` | Real. |
| `/settings` | `settings/settings-surface.tsx` | Real (credential vault). |
| `/catalog` | `catalog/page.tsx` (12 ln) | **`RouteStub` — not built.** |
| `/registry` | `registry/page.tsx` (55 ln) | Stub + live UI-module list. |

There is **no dataset route at all** today. `/catalog` is the lab buying surface
(SPEC §8.1), which is a different thing from browsing the canonical corpus.

### The API client seam

Three files, all under `web/src/data/`, and nothing above them knows where data
comes from:

- `client.ts` (843 ln) — the main seam. Zod wire schemas + snake→camel mapping.
  Real HTTP for `/tasks` (list), `/tasks/{id}` (identity only), `/jobs/*`,
  `/agents`, `/trials/{id}`, `/settings/credentials`. Still fixture-backed:
  `fetchTask`, `fetchCriteria`, `fetchTrials`, and all the `set*` mutations.
- `authoring-client.ts` — everything under `/authoring/*`. `authoringJson()` is
  the request helper (prefixes `API_BASE_URL`, sets `X-Dev-User`, raises
  `AuthoringRequestError` carrying status + `code` + `current_revision_id`).
- `hooks.ts` (1048 ln) — TanStack Query wrappers. `queryKeys` is a single
  central object; every hook keys off it.

Base URL: `process.env.NEXT_PUBLIC_GE_API_URL ?? "http://localhost:8000"`.
Auth: a single `X-Dev-User` header from `useIdentity().identity.userId`.

### Visual language

`web/src/app/globals.css` is the only place a colour literal may appear. Tokens:
`bg/panel/elev/elev2/border/border-soft/text/muted/faint/accent/ok/err/warn`,
`--radius: 7px`, mono + sans stacks. Two component classes exist — `.section-label`
and `.pulse-dot`. Everything else is Tailwind utilities.

Recurring page chrome, verbatim from `tasks/page.tsx` and `workbench.tsx`:

- Page header: `flex h-[37px] items-center gap-3 border-b border-border bg-panel px-3.5`
  with a `.section-label` title and a right-aligned `font-mono text-[11px] text-faint` count.
- Tables: `w-full border-collapse text-[12.5px]`, `border-b border-border-soft`
  rows, `hover:bg-elev`, cells `px-3.5 py-2.5`.
- Primitives: `Button` (`ui/button.tsx`, cva variants default/primary/ghost/danger),
  `Chip`/`Glyph` (`ui/chip.tsx`, tones neutral/accent/ok/warn/err), `StateChip`.
- Dense dev-tool register: 11–13px type, monospace for identifiers and digests,
  digests always truncated with the full value in `title=`.

Note: `tasks/page.tsx` uses `button-secondary` / `button-primary` class names
that **are not defined anywhere** in `globals.css`. New code should use the
`Button` component rather than propagate that.

### Test conventions

Vitest + jsdom, colocated `*.test.ts(x)` beside the file
(`web/vitest.config.mts`). Component tests render through a fresh
`QueryClientProvider`, set identity with `identityStore.setIdentity(PRESETS.*)`,
mock the client module with `vi.spyOn(api, "fn")` or stub `fetch` wholesale, and
assert on accessible roles/names. `next/navigation` is mocked per-file.

## 2. What the API actually serves today

Routers: `services/api/src/ge_api/routers/{tasks,bundles,authoring,catalog,jobs,trials,review,agents,settings,diagnostics,health}.py`.

### Can we list the canonical dataset? — **No.**

`grep` across all routers: **zero** references to `canonical_dataset_publications`,
`canonical_dataset_tasks`, `canonical_dataset_components`, or the legacy
`datasets` table. The 116 import/publish work landed the schema
(`db/tables/canonical_datasets.py`) and the service
(`services/harbor_dataset_publish.py`) but **no HTTP surface**.

### Can we list its tasks? — **Yes, indirectly.**

`services/harbor_dataset_publish.py:915` publishes every imported task with
`provenance=TaskProvenance.BENCHMARK_REFERENCE`, and those rows are
`visibility=benchmark`, which `services/visibility.py:80` makes readable by every
principal. So:

```
GET /tasks?provenance=benchmark_reference&limit=50&offset=0
```

returns exactly the canonical corpus, paginated, with `total`. `GET /tasks` also
supports `q` (ILIKE over title+name), `domain`, `difficulty`, `state`,
`visibility`, repeatable `tag` and `app_slug` (ANDed), `contributor_id`,
`profile_version`, `has_golden_trajectory`, `include_superseded`.

What it does **not** support: filtering by dataset id, or any dataset-scoped
ordering. Corpus order (`canonical_dataset_tasks.ordinal`) is unreachable.

### Can we read a task's manifest / file tree? — **No, not for a published task.**

- The manifest format exists: `packages/ge-core/src/ge_core/layer_manifest.py`
  — `LayerEntry(path, digest, size, directory, mode)`, modes constrained to
  `0644`/`0755`, canonical JSON, `sha256:` digests.
- `canonical_dataset_tasks.bundle_manifest_digest` names each task's manifest
  object, and `tasks.archive_digest` names its bundle object in GCS.
- A tree endpoint exists — but **only for drafts**:
  `GET /authoring/drafts/{draft_id}/tree` → `{entries[{path, directory, digest,
  size_bytes}], total, limit, offset}` and
  `GET /authoring/drafts/{draft_id}/files/{path}` → `{revision_id, path, content}`.
- There is no `GET /tasks/{task_id}/tree` or `/files/{path}` equivalent. Reading
  a published task's tree today means forking it into a draft first, which is
  what `loadAuthoringWorkspace()` in `authoring-client.ts` already does
  (`POST /authoring/tasks/{id}/drafts`) — a write, and unavailable to read-only
  identities.

Note the draft tree entries carry `path/directory/digest/size_bytes` but **not**
`mode`, even though the manifest records it.

### What a task detail page *can* read today

| Need | Endpoint | Verdict |
|---|---|---|
| Task metadata, tags, app_slugs, digests | `GET /tasks/{task_id}` → `TaskDetail` | Real |
| Validity gate + outcome | same response, `validity_gate` | Real |
| Bundle download (GCS) | same response, `bundle_url` (presigned via storage port) | Real |
| Instruction text | `GET /authoring/tasks/{task_id}/workspace` → `instruction` | Real, read-only, no draft needed |
| `task.toml` source | same response, `task_toml` | Real |
| Criteria (RewardKit) | same response, `criteria` | Real |
| File tree + per-file sizes/digests/modes | — | **Missing** |
| MCP servers / apps declared in task.toml | only as raw `task_toml` text, plus `task.app_slugs` | Partial |
| Which dataset a task belongs to, and its ordinal | — | **Missing** |
| Trials/scores for a task | `GET /trials?...` exists; the web `fetchTrials` is still a fixture | Partial |

`TaskWorkspaceRead` (`authoring_schemas.py:177`) is the single most useful
under-used endpoint for this work: `{task, validity_gate, instruction,
task_toml, criteria, can_edit}` for any **visible immutable task**, no write, no
draft. The web app currently only reaches it through `loadAuthoringWorkspace`,
which discards most of it and force-creates a draft.

### The "run" affordance

`POST /jobs` with `{task_id, agents|targets, credential_id}` is real and wired:
`client.ts:startRun` → `hooks.ts:usePlatformRun` → the workbench's Run button.
The launch surface already exists at `/tasks/[id]`, so a dataset browser's run
affordance should link there rather than duplicate credential/agent selection.

## 3. API gaps, stated once

1. `GET /datasets` — list canonical dataset publications (name, version, task
   count, licence, source revision, converter, created_at).
2. `GET /datasets/{dataset_id}` — one publication with its provenance and its
   component bindings (`canonical_dataset_components`).
3. `GET /datasets/{dataset_id}/tasks` — membership in `ordinal` order, joined to
   the task rows, with the per-membership facts that live only on
   `canonical_dataset_tasks`: `harbor_name`, `bundle_path`, `step_count`,
   `criterion_count`, `dimensions`, `app_identities`, `environment_type`,
   `verifier_environment_mode`.
4. `GET /tasks/{task_id}/tree` — the published task's layer manifest as entries
   `{path, directory, digest, size_bytes, mode}`. The draft analogue exists and
   should be the shape, plus `mode`.
5. `GET /tasks/{task_id}/files/{path}` — read one text file from a published
   task without forking it.
6. `dataset_id` (or `dataset`) as a filter on `GET /tasks`.

None of these need new storage work — every field named above is already a
column or already in the layer manifest.

---

# Survey addendum — the Bench hierarchy brief

Added after the principal's annotated-screenshot brief (sectors → benchmarks →
tasks → task composition + runs → traces). Everything below is new research
prompted by that brief; §1–3 above stand unchanged.

## 4. The existing Bench surface

`web/src/app/(app)/bench/bench-index.tsx` (138 ln) and
`bench/[trial]/bench-trial.tsx`. This is the visual language the brief says to
extend, and it is worth naming precisely because the annotation points at it:

- A `section` per task: `rounded-[var(--radius-lg)] border border-border bg-panel`,
  with an `bg-elev` header carrying the monospace `org/name`, the validity-gate
  chip, and a **spread chip** — `all agents failed` (err) / `agents split`
  (accent) / `all agents passed` (ok), computed in `Spread()`.
- A `ul` of trial rows beneath it. Each row: a 42px monospace score coloured
  ok/err (and a **dash, never a zero**, for a void trial), then
  `agent` over `model · N steps · N tool calls · duration`, an optional
  exception chip, and a right-aligned cost.
- The whole row is a `Link` to `/bench/{trialId}` — the trajectory reader.

**It is fed by bundled static JSON, not the API.** `web/src/data/real/`
(`manifest.json`, `verdicts.json`, `gates.json`, plus `public/trials/<id>.json`)
holds 14 trials across 7 tasks, extracted by `scripts/extract-trials.mjs`.
`RealTrialIndexEntry` carries `taskId`, `taskDigest`, `agent`, `model`,
`reward`, `stepCount`, `toolCallCount`, `startedAt`/`finishedAt`, `costUsd`,
`exceptionType` — exactly the Bench row.

## 5. Where "sector" lives — it already exists, nothing to invent

`tasks.domain` **is** the sector, and it is already a promoted column and
already a server-side filter on `GET /tasks`.

The chain, verified end to end:

1. `packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py:269` writes
   `apex_domain` into each task's `[metadata]`, and
   `loader.py:193-196` reads it back with the comment
   *"`domain` is APEX's vertical (\"Investment Banking\"); `category` is the
   coarser grouping. Both are promoted by the ingest, so both are read."*
2. `packages/ge-adapter-apex/tests/test_loader.py:43,132` pins the value:
   `domain = "Investment Banking"`.
3. `services/api/src/ge_api/services/bundles.py:312` promotes it:
   `domain=_first_str(metadata.get("domain"), metadata.get("category"),
   profile.get("domain")) or "uncategorized"`.
4. `routers/tasks.py:117` exposes it: `?domain=` is an exact-match filter.

So a sector is `tasks.domain`, human-readable, one per task, filterable today.
The slug also lands in `tasks.tags` — `adapter.py:242-246` builds
`keywords = [slugify(domain), slugify(expected_output), "apex-agents"]`, and
`bundles.py:317` reads `tags` from `metadata.tags` falling back to
`[task] keywords`.

**Two real gaps, neither requiring a taxonomy:**

- The coarser `category` ("professional-services") is only a *fallback* for
  `domain` and is **never promoted on its own**. If the principal wants a
  two-level sector family (coarse category → vertical), the coarse level exists
  in the bundle and not in the database.
- There is **no facet endpoint**. Nothing returns the distinct set of domains
  with counts, so rendering "benchmarks by sector" means either a new endpoint
  or paging the corpus (480 tasks at `max_page_size = 200`, so 3 requests).

## 6. Runs and traces — the level the API cannot serve yet

`GET /trials` accepts exactly the filters this hierarchy needs — `task_id`,
`task_name`, `agent_name`, `model_name`, `dataset_source`, `min_reward` —
**but** `routers/trials.py:180` restricts every non-admin to their own trials:

```python
if not principal.is_admin:
    conditions.append(Trial.submitted_by == principal.user_id)
```

with the standing comment *"Cached public trials for the task explorer
(SPEC 8.5) will need a broader rule; the narrow one is the safe default."*
That is precisely this brief's level 5. A browsing contributor asking "show me
every run of this task" gets an empty page today, and the emptiness is a
visibility rule rather than an absence of data.

**Traces are thinner still.** Two surfaces read trajectories:

- `/bench/[trial]` — real trajectory + diagnostics, but only for the 14
  **bundled** trials, fetched from `public/trials/<id>.json`.
- `/trials/[id]` — API-backed, and its transcript is deliberately **empty**:
  `data/client.ts:630` states the trial API promotes run metadata and rewards
  but not ATIF transcript steps, and that replaying demo steps under a real
  UUID would manufacture evidence.

So "the traces from each run" is real for the bundled corpus and unavailable
for API trials until the trial API serves ATIF.
