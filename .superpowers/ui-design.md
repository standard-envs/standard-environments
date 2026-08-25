# UI design — dataset → task browsing surface

Design follows the survey (`.superpowers/ui-survey.md`). Nothing here invents a
design system: every token, primitive, and page-chrome measurement is lifted
from `web/src/app/globals.css`, `web/src/components/ui/`, and the two pages that
already exist at `/tasks` and `/tasks/[id]`. No new dependencies.

## The product sentence

> "we should be able to map everything to gcs in the ui so its a list of tasks
> you can click into and see things. you can also run it… they all need to be
> listed"

Three obligations, in order: **list them all**, **click into one and see it**,
**run it**. A task's contents are described by its manifest — paths, sizes,
modes, digests — so seeing a task never downloads bytes.

## Information architecture

```
/datasets                      Datasets index — one row per canonical publication
  └ /datasets/[id]             Dataset detail — its N tasks, searchable, paginated
      └ /tasks/[taskId]/inspect  Task detail — read-only: instruction, files, criteria
          └ /tasks/[taskId]      Workbench — the existing authoring + run surface
```

Three new routes. `/tasks` (the flat contributor list) stays exactly as it is;
this is a parallel, corpus-first way into the same rows.

### Why a *new* task detail rather than reusing `/tasks/[id]`

`/tasks/[id]` is the contributor workbench. On mount it calls
`loadAuthoringWorkspace()`, which does `POST /authoring/tasks/{id}/drafts` — a
write, gated by `may_edit` (`services/authoring.py:536`). For a benchmark task
that a browsing user does not own, that request 404s. So the existing task page
is structurally unable to show the 480-task corpus to the people meant to browse
it. `/tasks/[taskId]/inspect` is read-only by construction: `GET /tasks/{id}`
plus `GET /authoring/tasks/{id}/workspace`, neither of which writes anything.

The two pages cross-link, so nothing is hidden from a contributor who owns the
task.

### Why the dataset id can be a non-UUID sentinel

`GET /datasets` does not exist yet (survey §3). Rather than ship a page that can
only error, `fetchDatasets()` calls the proposed endpoint and, when the route is
absent (404/405/501), falls back to a single **derived** row describing the
benchmark corpus, whose task count is the real `total` from
`GET /tasks?provenance=benchmark_reference&limit=1`. That row's id is the
sentinel `"benchmark"` — not a UUID, so it can never collide with a real
publication id.

This is the switch, not the migration: when `/datasets` lands, the same function
returns real rows, the derived row disappears, and no page changes.

## Page 1 — `/datasets`

Header in the standard shape (`h-[37px] border-b border-border bg-panel px-3.5`,
`.section-label` title, right-aligned `font-mono text-[11px] text-faint` count).

A table in the `/tasks` register (`text-[12.5px]`, `border-b border-border-soft`
rows, `px-3.5 py-2.5` cells, `hover:bg-elev`):

| Dataset | Version | Tasks | Licence | Source revision |
|---|---|---|---|---|

The dataset cell links to `/datasets/[id]`. Derived rows carry a
`Chip tone="warn"` reading `derived`, and the page shows one line naming the
missing endpoint so nobody mistakes the fallback for provenance.

## Page 2 — `/datasets/[id]`

The corpus browser. This is where "they all need to be listed" is discharged.

- **Header** — dataset name + version, a `Chip` per known provenance fact, and
  `1–50 of 480` on the right, computed from the page window and `total`.
- **Filter bar** — a search input bound to the API's `q`, and a domain input
  bound to `domain`. Both are real server-side filters
  (`routers/tasks.py:111-120`); neither filters client-side, so the count stays
  truthful. Changing either resets the offset to 0.
- **Task table** — 50 rows per page, `Previous page` / `Next page` buttons
  disabled at the ends, exactly as `/tasks` does it.

| Task | Domain | Difficulty | Apps | Digest | Files |
|---|---|---|---|---|---|

  The task cell links to `/tasks/[taskId]/inspect`. `Digest` is truncated to 13
  characters with the full value in `title=`, matching `workbench.tsx:114`.
  `Files` is the run/inspect affordance column: an `Inspect` link and a `Run`
  link into `/tasks/[taskId]`.
- **Provenance panel** — licence expression, licence source, source upstream,
  source revision, converter name/version, harbor version. Rendered when
  `GET /datasets/{id}` answers; otherwise one clearly-labelled unavailable
  panel naming the endpoint.

Data comes from `GET /tasks?provenance=benchmark_reference&…` today. When
`GET /datasets/{id}/tasks` lands, the membership call replaces the provenance
filter and gains corpus `ordinal` ordering, `step_count`, `criterion_count`,
`dimensions`, and `bundle_path` — the columns the table already has room for.

## Page 3 — `/tasks/[id]/inspect`

Two panes under a header, mirroring `workbench.tsx`'s
`grid-rows-[auto_1fr]` + `lg:grid-cols-[…_1px_…]` layout so the two pages feel
like one app.

**Header** — `org / name`, `v{version}`, `StateChip`, a `Chip` for domain, a
digest `Chip` truncated to 13 chars, then on the right: `Open in workbench`
(link to `/tasks/[id]`) and a primary `Run` button. `Run` links to the workbench
because that is where credential and agent selection already lives (ticket 104
owns the eventual dedicated launch); it is disabled with an explanatory
`title=` for read-only identities rather than hidden, so the affordance is
visible and its unavailability is legible.

**Left pane — what the task asks for**

1. `Instruction` — the `instruction` string from the workspace endpoint,
   rendered as preformatted text, scrollable, clamped by its container.
2. `Environment` — derived from `task_toml`: docker image, network mode, cpus,
   memory, plus the declared `[[environment.mcp_servers]]` entries as a small
   table of name / transport / command. APEX tasks do declare these
   (`ge_adapter_apex/loader.py:203`), and they are the single most interesting
   thing about a task that nothing in the UI shows today.
3. `Apps` — `task.app_slugs` as chips.
4. `task.toml` — the raw source in a collapsible `<details>`, because the
   derived view is a reading aid and the source is the truth.

**Right pane — what the task *is***

1. `Files` — the manifest tree: every entry's path, size, mode, and digest.
   Directories render as a header row; files as monospace rows with a
   right-aligned byte count and a truncated digest. A footer states
   `N files · M directories · X.X MB`, computed from the manifest — never from a
   download. When the tree endpoint is unavailable, one labelled panel names
   `GET /tasks/{id}/tree` and the bundle's GCS link stays available beneath it.
2. `Bundle` — `bundle_url` from `TaskDetail`, the presigned object-storage URL.
   This is the "map everything to GCS" line: the page names the archive digest,
   the storage address, and hands over a link to the bytes without fetching them.
3. `Criteria` — the RewardKit criteria from the workspace endpoint: statement,
   kind, weight, dimension.
4. `Validity gate` — the recorded gate outcome, reusing the same vocabulary the
   workbench footer uses.

## Components

- `web/src/components/file-tree.tsx` — renders `readonly ManifestEntry[]`. Pure,
  props-in/DOM-out, no fetching, so it is trivially testable and reusable by the
  draft surfaces later.
- `web/src/components/unavailable-panel.tsx` — the one honest shape for "this
  endpoint does not exist yet": a `Chip tone="warn"` reading `api gap`, the
  method + path, and one sentence saying what would appear here. Used in three
  places, which is why it is a component rather than three ad-hoc paragraphs.

## Data layer

New file `web/src/data/dataset-client.ts`, alongside `client.ts` and
`authoring-client.ts` and following their conventions exactly: zod wire schemas,
snake→camel at the boundary, `X-Dev-User`, `API_BASE_URL`, an `AbortSignal`
parameter on every read.

| Function | Endpoint | Status |
|---|---|---|
| `fetchDatasets` | `GET /datasets` | **proposed**, falls back to derived |
| `fetchDataset` | `GET /datasets/{id}` | **proposed**, resolves `null` when absent |
| `fetchDatasetTaskPage` | `GET /tasks?provenance=benchmark_reference` | real |
| `fetchTaskInspection` | `GET /tasks/{id}` + `GET /authoring/tasks/{id}/workspace` | real |
| `fetchTaskTree` | `GET /tasks/{id}/tree` | **proposed**, resolves `null` when absent |

**The rule for a proposed endpoint**: a response that means *this route does not
exist* (404, 405, 501) resolves to `null`, and the page renders an
`UnavailablePanel`. Every other failure — 403, 500, a malformed body — throws,
because a permissions bug and a network failure must not be disguised as a
missing feature. That distinction is what keeps the stub honest.

Hooks go in `web/src/data/hooks.ts` beside the existing ones, keyed through the
central `queryKeys` object.

## Deliberately out of scope

- Client-side full-text search over 480 tasks. The server has `q`; a second
  search that disagrees with the count is worse than no search.
- File *content* viewing. `GET /tasks/{id}/files/{path}` does not exist, and the
  manifest is enough to see what a task contains.
- A dedicated launch surface. Ticket 104 owns it; `Run` links to the workbench.
- Any backend code. Every gap is reported, none is filled in this branch.
