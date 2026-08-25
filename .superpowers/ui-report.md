# UI report — dataset → task browsing surface

Branch `feat/ui-task-browser`, base `723555c`. Four commits, no push.
Companion docs: `.superpowers/ui-survey.md`, `.superpowers/ui-design.md`.

## Survey summary

The web app has one route tree under `web/src/app/(app)/`, a nav table with a
capability predicate per entry (`web/src/lib/nav.ts`), and a three-file API seam
(`web/src/data/{client,authoring-client,hooks}.ts`). `/catalog` is a stub;
`/tasks` and `/tasks/[id]` are real. There was **no dataset surface of any kind**.

On the API side, the 116 canonical-import work landed the schema
(`canonical_dataset_publications`, `_tasks`, `_components`) and the publish
service, but **no HTTP routes** — zero references to those tables across every
router. The corpus is still reachable, because
`services/harbor_dataset_publish.py:915` publishes every imported task with
`provenance=benchmark_reference` at `visibility=benchmark`, which
`services/visibility.py:80` makes readable by every principal. So
`GET /tasks?provenance=benchmark_reference` **is** the canonical 480 today,
with the server's own `q`, `domain`, `tag`, and `app_slug` filters.

Two findings worth the controller's attention beyond the endpoint list:

1. **`/tasks/[id]` cannot show the corpus.** The workbench calls
   `loadAuthoringWorkspace()`, which `POST`s an authoring draft and is gated by
   `may_edit` (`services/authoring.py:536`). For a benchmark task the browsing
   user does not own, that 404s. The existing task page is structurally unable
   to serve the people this corpus is for — which is why the read-only
   inspector below is a new route rather than a tab.
2. **`GET /authoring/tasks/{task_id}/workspace` is the under-used endpoint.** It
   returns `{task, validity_gate, instruction, task_toml, criteria, can_edit}`
   for any *visible immutable* task, with no write and no draft. Everything the
   task detail page shows except the file tree comes from it plus
   `GET /tasks/{id}`.

## Design decisions

- **Three new routes**, corpus-first, leaving `/tasks` untouched:
  `/datasets` → `/datasets/[id]` → `/tasks/[id]/inspect` → `/tasks/[id]`.
- **No new design system and no new dependencies.** Every measurement, token,
  and primitive is lifted from `globals.css`, `components/ui/`, and the two
  pages that already exist. (Note: `tasks/page.tsx` uses `button-secondary` /
  `button-primary` and `text-danger`, none of which are defined anywhere — new
  code uses the `Button` component and `text-err`.)
- **A derived dataset row instead of a dead page.** While `GET /datasets` is
  absent, `fetchDatasets()` returns one row for the benchmark corpus whose task
  count is the *real* total from the task index, marked `derived` on screen and
  named as a gap below the table. Its id is the sentinel `"benchmark"` — not a
  UUID, so it can never collide with a real publication id. When the endpoint
  lands the same function returns real rows and no page changes.
- **The rule that keeps the stubs honest.** A response meaning *this route does
  not exist* (404, 405, 501) resolves to `undefined` and renders an
  `UnavailablePanel` naming the method and path. Every other failure — 403,
  500, a malformed body — throws. A permissions bug must never be disguised as
  a missing feature. One acknowledged wart: while a route is absent, "no such
  dataset" and "no such route" are the same 404; that collapses to
  "unavailable", which is the safe direction.
- **Filters are the server's.** `q` and `domain` go to the API so the
  `1–50 of 480` beside them stays truthful. No client-side search.
- **Nothing is downloaded to browse.** The file tree renders from the layer
  manifest — paths, sizes, modes, digests — and the bundle is a link to the
  presigned object-storage URL the API already returns in `TaskDetail`.

## What is built

| Path | What it does | Data |
|---|---|---|
| `web/src/app/(app)/datasets/page.tsx` + `datasets-index.tsx` | Datasets index: name, version, task count, licence, source revision | derived today, real when `/datasets` lands |
| `web/src/app/(app)/datasets/[id]/page.tsx` + `dataset-detail.tsx` | The corpus browser: server-side search + domain filter, 50/page, honest window, per-row Inspect and Run | **real** — `GET /tasks?provenance=benchmark_reference` |
| `web/src/app/(app)/tasks/[id]/inspect/page.tsx` + `task-inspector.tsx` | Read-only task detail: instruction, environment, MCP servers, `task.toml` source, file tree, bundle/GCS, criteria, validity gate | **real** except the tree |
| `web/src/components/file-tree.tsx` | Manifest tree — path, mode, size, digest, plus a files/dirs/bytes footer | pure component |
| `web/src/components/unavailable-panel.tsx` | The one shape for "this endpoint does not exist yet" | — |
| `web/src/data/dataset-client.ts` | The corpus-browsing seam | see gaps |
| `web/src/lib/task-toml.ts` | Narrow reader for `[environment]` and `[[environment.mcp_servers]]` | — |
| `web/src/lib/nav.ts` | `Datasets` nav entry, visible to every identity | — |
| `web/src/data/hooks.ts` | `useDatasets`, `useDataset`, `useCorpusTasks`, `useTaskInspection`, `useTaskManifest` | — |
| `web/src/data/client.ts` | Exports `taskReadWireSchema` / `taskPageWireSchema` so the corpus mapper is not a second copy of the wire contract | — |

**Real against the deployed API right now:** the corpus listing with its count
and filters, paging, every task's instruction, `task.toml`, derived environment
and MCP servers, criteria, validity gate, content digest, storage address, and
the presigned bundle URL.

**Stubbed, each with a labelled panel naming its endpoint:** the datasets index
provenance, the dataset provenance block, and the per-task file tree.

`task.toml` deserves a note: it is read by a ~170-line scanner, not a TOML
parser. It reads exactly `[environment]` and `[[environment.mcp_servers]]`, on
the subset those two use, matching table names exactly so `[verifier.environment]`
— present in every APEX bundle with the same key names — is never mistaken for
`[environment]`. It is a reading aid rendered *beside* the raw source, whose
worst failure is showing one field fewer. A general parser would be a
dependency and a correctness liability for that.

## API gaps for the controller

Every field named below is already a column or already in the layer manifest;
none needs new storage work.

1. **`GET /datasets`** — list canonical publications: name, version, task count,
   licence expression, source revision, created_at. *Removes the derived
   fallback in `fetchDatasets`.*
2. **`GET /datasets/{dataset_id}`** — one publication's provenance:
   `source_upstream`, `source_revision_kind`/`_value`, `source_digest`,
   `converter_name`/`_version`, `harbor_version`, `license_expression`,
   `license_source`, `notices`. Ideally its `canonical_dataset_components`
   bindings too. *Fills the provenance panel on `/datasets/[id]`.*
3. **`GET /datasets/{dataset_id}/tasks`** — membership in `ordinal` order joined
   to the task rows, carrying what lives only on `canonical_dataset_tasks`:
   `harbor_name`, `bundle_path`, `step_count`, `criterion_count`, `dimensions`,
   `app_identities`, `environment_type`, `verifier_environment_mode`. *Replaces
   the provenance filter and gives the table corpus order and real counts.*
4. **`GET /tasks/{task_id}/tree`** — the published task's layer manifest as
   `{entries: [{path, directory, digest, size_bytes, mode}], total, limit,
   offset}`. The draft analogue at `GET /authoring/drafts/{id}/tree` is exactly
   this shape **minus `mode`**, which the manifest does record
   (`ge_core/layer_manifest.py`) and the file tree already renders. *The single
   highest-value gap: it is the "map everything to GCS" half of the request.*
5. **`GET /tasks/{task_id}/files/{path}`** — read one text file from a published
   task without forking it. Not consumed yet; named because it is the natural
   next step once the tree exists.
6. **`dataset_id` as a filter on `GET /tasks`** — cheap, and it makes gap 3
   optional rather than required.

## Verification

Run on the repo's pinned Node (`.nvmrc` → 24.14.0). On Node 26 the whole
pre-existing suite fails with `window.localStorage` undefined — reproduced on
the untouched base commit, so it is an environment mismatch, not a regression.

```
$ ./node_modules/.bin/tsc --noEmit && ./node_modules/.bin/eslint
TYPE-CHECK + LINT GREEN

$ ./node_modules/.bin/vitest run
 Test Files  40 passed (40)
      Tests  669 passed (669)
```

Base `723555c` was 625 tests across 36 files; this branch adds **44 tests**
across 7 files (6 `task-toml`, 12 `dataset-client`, 5 `file-tree`, 3 `utils`,
4 datasets index, 7 dataset detail, 7 task inspector).

Playwright was not run, per instruction. No backend code was written.

## Concerns

- **The derived fallback is a judgement call.** It makes `/datasets` useful
  today and it is labelled everywhere it shows, but it is still a row the
  server never sent. If the controller would rather the page simply say "no
  datasets endpoint", deleting the fallback branch in `fetchDatasets` is a
  five-line change and the tests for both paths already exist.
- **The corpus is identified by provenance, not by dataset.** With two published
  datasets, `/datasets/[id]` would show the union of both under either id. That
  is correct while exactly one canonical dataset exists and wrong the moment a
  second does — gap 3 or gap 6 closes it, and it should close before a second
  import lands.
- **`/tasks/[id]` remains broken for benchmark tasks.** The Run affordance links
  there because that is where credential and agent selection lives, so a
  browsing user who clicks Run on a task they do not own reaches a page that
  404s. Ticket 104's launch surface is the real fix; a read-only launch path off
  `POST /jobs` would be the smaller one.
- **No `mode` in the draft tree.** If gap 4 is implemented by reusing the draft
  tree's response model verbatim, the mode column will render `—` for every row
  even though the manifest holds the value.
