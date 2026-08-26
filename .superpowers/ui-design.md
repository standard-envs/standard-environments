# UI design — the benchmark hierarchy

Supersedes the first design pass. The principal's annotated-screenshot brief is
the binding IA; where the earlier pass conflicts, the brief wins and the
conflict is recorded in `.superpowers/ui-report.md`.

Design follows the survey (`.superpowers/ui-survey.md`, §1–3 plus the addendum
§4–6). Nothing here invents a design system: every token, primitive, and
measurement is lifted from `web/src/app/globals.css`, `web/src/components/ui/`,
and the pages that already exist at `/bench`, `/tasks`, and `/tasks/[id]`. No
new dependencies.

## The brief, verbatim

> Benchmarks by sector — top benchmarks or most popular are higher in each
> sector. When you click into a benchmark you see all the tasks; when you click
> into a task you can see what it is comprised of; for each task you can also
> see each run and the traces from each run.

Five levels. The existing Bench surface is the front door and its visual
language is the one to extend.

## Information architecture

```
/benchmarks                     sectors, each listing its benchmarks, ranked
  └ /benchmarks/[id]            one benchmark → all its tasks (?sector= filters)
      └ /tasks/[taskId]/inspect task composition + that task's runs
          └ /bench/[trialId]    the trajectory + diagnostics reader (existing)
             /trials/[trialId]  the API-backed trial review (existing)
```

Three new routes; the two trace surfaces already exist and are **linked into,
never rebuilt**. `/tasks` (the flat contributor list) is untouched.

### Sector is a real column, not a taxonomy we invent

`tasks.domain` is APEX's vertical — "Investment Banking" — promoted by
`services/bundles.py:312` and filterable as `GET /tasks?domain=`. Nothing is
invented client-side. Survey addendum §5 has the full chain.

### What a sector groups, given one benchmark

Today there is exactly one canonical publication (apex-agents) whose 480 tasks
span many verticals. So a benchmark belongs to *every sector its tasks cover*,
and the index reads:

```
INVESTMENT BANKING                                        37 tasks
  apex-agents                                    37 tasks · 1 benchmark
MANAGEMENT CONSULTING                                     29 tasks
  apex-agents                                             29 tasks
```

This is the correct generalisation, not a workaround: a second benchmark appears
under whichever sectors its own tasks cover, and the ranking within a sector is
by that benchmark's task count in that sector. It also makes the sector row
useful immediately — clicking one lands on the benchmark pre-filtered to it.

### Ranking: "top or most popular"

Most-run is the ranking the brief asks for and **the API cannot serve it**:
`GET /trials` is own-trials-only for non-admins (survey §6), so a browsing user
cannot count runs. The index therefore ranks by task count within the sector,
labels the column `tasks`, and states the ranking basis on screen. When trial
visibility widens, the rank key changes and the layout does not.

### Why the task detail is `/tasks/[id]/inspect` rather than a nested route

One canonical URL per task, reachable from the benchmark table and from
`/tasks`. It is also read-only by construction: `/tasks/[id]` is the authoring
workbench, which `POST`s a draft gated by `may_edit` and 404s for anyone
browsing a task they do not own — structurally unable to serve this hierarchy.

## Page 1 — `/benchmarks`

Extends the Bench register: one `rounded-[var(--radius-lg)] border border-border
bg-panel` section per sector, with a `bg-elev` header carrying the sector name
and its task count, and a `ul` of benchmark rows beneath — the same shape
`bench-index.tsx` uses for task → trials.

- Header: `.section-label` "Benchmarks", right-aligned
  `N sectors · M benchmarks · K tasks`.
- Sector sections ordered by task count descending; benchmark rows within a
  sector likewise.
- Each benchmark row links to `/benchmarks/[id]?sector=<domain>`.
- One line under the header states the ranking basis and names the gap:
  ranked by task count, because run counts need trial visibility to widen.

## Page 2 — `/benchmarks/[id]`

The corpus browser, as built in the first pass, plus the sector dimension.

- Header: `Benchmarks / org/name`, version chip, `derived` chip when the row is
  synthesised, and `1–50 of 480` computed from the page window and `total`.
- **Sector chip row**: every sector this benchmark covers, with counts, as
  toggle chips. Selecting one sets the `domain` filter. Arriving with
  `?sector=Investment%20Banking` pre-selects it, which is what the index links
  to.
- Search input bound to the API's `q`. Both filters are the *server's*, so the
  count beside them stays truthful; a client-side filter that disagreed with
  `total` would make the count a lie.
- Task table, 50 per page: task, sector, difficulty, apps, digest, and an
  Inspect / Run action pair.
- Provenance panel (licence, upstream, revision, converter, Harbor version)
  when `GET /datasets/{id}` answers; a labelled gap panel otherwise.

## Page 3 — `/tasks/[id]/inspect`

Two panes under a header, mirroring `workbench.tsx`'s grid so the pages feel
like one app.

**Left — what the task asks for**: instruction preview; environment derived
from `task.toml` (image, network, resources) with the declared
`[[environment.mcp_servers]]` as a name/transport/command table; app chips; the
raw `task.toml` in a `<details>`.

**Right — what the task *is***: the manifest file tree (path, mode, size,
digest, and a files/dirs/bytes footer, computed without downloading anything);
the bundle's content digest, storage address, and presigned object-storage
link; criteria; validity gate.

**New: a Runs section**, the brief's fourth and fifth levels, in the Bench row
language exactly — 42px score coloured ok/err with a dash for a void trial,
`agent` over `model · N steps · N tool calls · duration`, an exception chip,
right-aligned cost, and the whole row a link to its trace.

Two sources, merged and labelled by provenance rather than silently blended:

1. The **bundled corpus** (`web/src/data/real/`), matched on `taskId` or
   `taskDigest`. These are real recorded runs whose rows link to
   `/bench/[trialId]`, where the trajectory actually renders.
2. **`GET /trials?task_id=`**, the caller's own runs, linking to
   `/trials/[trialId]`.

When both are empty the section says so *and* names why: trial listing is
own-trials-only for non-admins, so an empty list is a visibility rule rather
than an absence of runs. A spread chip (`all agents failed` / `agents split` /
`all agents passed`) sits in the section header, reusing the reasoning that
makes `bench-index.tsx` worth reading — those are different findings and naming
one sends the reader to the trace asking the right question.

## Data layer

`web/src/data/dataset-client.ts`, following `client.ts` conventions: zod at the
wire, snake→camel at the boundary, `X-Dev-User`, an `AbortSignal` on every read.

| Function | Endpoint | Status |
|---|---|---|
| `fetchDatasets` | `GET /datasets` | **proposed**, derived fallback |
| `fetchDataset` | `GET /datasets/{id}` | **proposed**, `undefined` when absent |
| `fetchSectorFacets` | `GET /tasks/facets?field=domain` | **proposed**, derived by paging |
| `fetchCorpusTaskPage` | `GET /tasks?provenance=benchmark_reference` | real |
| `fetchTaskInspection` | `GET /tasks/{id}` + `GET /authoring/tasks/{id}/workspace` | real |
| `fetchTaskRuns` | `GET /trials?task_id=` + bundled corpus | real, visibility-capped |
| `fetchTaskManifest` | `GET /tasks/{id}/tree` | **proposed**, `undefined` when absent |

**The rule for a proposed endpoint**: a response meaning *this route does not
exist* (404, 405, 501) resolves to `undefined` and the page renders an
`UnavailablePanel` naming it. Every other failure — 403, 500, a malformed body
— throws. A permissions bug must never be disguised as a missing feature.

**The derived sector fallback** pages `GET /tasks?provenance=benchmark_reference`
at the server's `max_page_size` of 200 and tallies `domain`, capped at 10 pages
and reporting `truncated` if it hits the cap. Three requests cover today's 480
tasks. It is bounded, it is labelled on screen, and it disappears the moment a
facet endpoint exists.

## Deliberately out of scope

- Rebuilding the trajectory reader. `/bench/[trial]` and `/trials/[id]` exist;
  this hierarchy links into them.
- Client-side full-text search. The server has `q`.
- A dedicated launch surface — ticket 104 owns it; `Run` links to the workbench.
- Any backend code. Every gap is reported, none is filled in this branch.
