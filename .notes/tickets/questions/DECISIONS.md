# Decisions needed before dispersal

58 blocking questions came out of the five harvests. Most are technical and I have made a
call on them (§2). These twelve are yours: each one changes what gets built, costs money, or
declares existing work re-derivable.

Full reasoning for each is in the harvest file named in brackets.

---

## 1. Decisions only you can make

### D1 — Storage target for ticket 005 [corpus 5a]
The acceptance says "under 5 GB for 100 tasks". The 100 tasks contain **5.31 GB of distinct
content**, so a perfect content-addressed store with zero overhead cannot pass. The number is
below the physical floor and silently mandates the one option the ticket's prose argues
against (store nothing, point at the filesystem).

- **Recommend:** keep per-file CAS, set the bar at **≤6.5 GB for 100** and **≤15 GB for all
  480**, against ~116 GB today. A 90% reduction, and a claim that is true.
- Alternative: external reference, ~0 GB, and accept D2's consequences.

### D2 — Do we accept the silent failures of "store by reference"? [corpus 5b]
If bundle bytes leave the blob store, four things break and **all four are silent**:
`bundle_url` returns null for all 480 tasks with no error; the integrity check at
`bundles.py:117` short-circuits to *pass*, disarming the one alarm for "indexed but not
stored"; the platform gains a dependency on a laptop path that no other host can resolve; and
the corpus becomes mutable under the index, which is exactly what caused this morning's drift.

- **Recommend:** no. Store the bytes (per-file CAS). This is the same decision as D1.

### D3 — Declare the existing blob store re-derivable? [corpus 5c, 5d]
Three near-misses in 005 all resolve cleanly if we change the archive format once: make
packing hardlink-blind, and build the CAS manifest from the packer's file set rather than
Harbor's. Doing so **changes every existing `archive_digest`** — 306 blobs, 294 rows.

- **Recommend:** yes, as one deliberate "archive format v2" decision rather than three
  separate near-misses. Cheap now, expensive after anyone has bought a bundle.
- This repo now has **three different manifests of a tree** (Harbor's digest set, the packer's
  `rglob("*")` set, the CAS manifest) which disagree about which files count. That needs
  writing down whichever way you decide.

### D4 — What is the P0 exit criterion? [runtime Q2]
Ticket 015 says "a real agent and model, not `nop`". SPEC §9 only requires a **stock Harbor
agent**, and `oracle` is one. The ticket added a model-spend requirement the spec never made,
and a real agent run is the single largest schedule risk in the wave (3600s timeout, nine
stdio MCP servers, 5.4 GB image) whose failure would say nothing about whether our platform
works.

- **Recommend:** oracle rung is the **binding** exit criterion; one real-agent trial recorded
  alongside as evidence.

### D5 — Which judge credential, and do we pay for it? [runtime Q1]
All 480 tasks are judged by `openai/gpt-5-mini`; there are no programmatic dimensions. `nop`
is free (test.sh short-circuits without calling the judge). **`oracle` cannot avoid the
judge**, so the exit criterion needs a working credential either way.

- **Recommend:** an `OPENAI_API_KEY` on the rubric's own `gpt-5-mini`. Cents per trial.
- Avoid the agent-judge paths (`codex`, `claude-code`) here: that is precisely where the
  blind-judge failure lives that ticket 016 exists to fix, and you do not want an unfixed
  failure mode inside your exit criterion.
- Note: `gpt-4.1` and `gpt-4o` are verified broken (rewardkit always sends `reasoning_effort`).

### D6 — Does `visibility` replace the state-based rule or AND with it? [schema Q7.1]

**RESOLVED [SPEC §11 R1].** Principal: tasks are visible to others only if the author chooses to share or collaborate. Visibility ANDs with state; the 294 existing rows backfill to private.
Highest-stakes question in the schema cluster. Today what a user sees is derived from task
state. 007 adds an explicit visibility column. If it replaces the old rule, previously-hidden
tasks may become visible; if it ANDs, some tasks become unreachable.

- **Recommend:** AND, with the 294 existing rows backfilled to private. Backwards-compatible
  by default, per CLAUDE.md rule 5.

### D7 — After the manifest refresh, 480 or 724 task rows? [corpus 3c, 6a]

**RESOLVED [SPEC §11 R3].** Principal: "the tasks are also safe to reimport to the db.. 480 total". Truncate and re-ingest to 480 clean rows, after the manifest refresh.
Refreshing `dataset.toml` makes the existing 294 rows unreachable by name. Ingesting all 480
on top gives 724 rows, of which 244 are superseded versions of the pre-refresh corpus.

- **Recommend:** truncate and re-ingest to 480 clean rows. The 294 predate the schema changes
  in D15–D21 anyway and have no trials attached worth preserving.
- Alternative: keep them as version history, and accept that 244 rows point at content that no
  longer exists on disk.

### D8 — `credential_source` allowed values [corpus 13c]
The spec says a `byo_*` trial is **ineligible for delivery**, checked at submission, but never
enumerates the values and no submission path exists to check it. This is a commercial rule, so
it is yours: what counts as BYO, what counts as platform-funded, and what happens to a trial
whose credential source is unknown.

- **Recommend:** `platform` | `byo_oauth` | `byo_api_key` | `unknown`, with `unknown` treated
  as ineligible, so the safe answer is the default.

### D9 — Where do MCP components come from? [images Q2, Q3]

**RESOLVED IN PART [SPEC §11 R4].** Principal: MCPs are chosen from a selector or added by GitHub address, and the image builds them dynamically. Still open: the component *descriptor format* and what pins a version.
There is no source today: `catalog/` is empty, and nothing defines what an MCP component *is*.
018 cannot build an image from a selection until something can be selected. This is the real
new design work in the wave and it is now P1 per your rescope.

- **Recommend:** a component descriptor pinned by git SHA, seeded from apex's eleven MCP
  servers as the first catalog entries. They are real, they work, and they give the selector
  something to select on day one.

### D10 — When is a composed image built? [images Q7]
Authoring time (slow first save, fast runs), submission time (validity gate can certify it),
or run time (nothing prebuilt, every run pays). Affects the whole authoring UX.

- **Recommend:** at submission, so the gate certifies exactly what will run, with an explicit
  "build now" action during authoring for people iterating.

### D11 — `ng` or `ge`? [runtime Q1, live bug]
The spec says `[ng] profile_version`; the code writes `[ge]`. The harvest calls this a live
bug rather than a future migration event. `ng` was always a placeholder.

- **Recommend:** `ge` everywhere, amend the spec. The code is already right and it is the
  cheaper direction.

### D12 — Per-worktree databases [collisions §0]
`ge` and `ge_test` on localhost are **one shared resource across every worktree**, and the
suite drops and recreates schema. Two worktrees testing simultaneously will corrupt each
other. Also: `data_dir` defaults to `cwd/.ge-data`, so each worktree gets its own blob store —
good isolation, but at ~71 GB each that is a real disk bill.

- **Recommend:** per-worktree database names (`ge_test_<ticket>`), and a shared blob store
  path via `GE_DATA_DIR` so the 71 GB is not multiplied.

### D13 — Can a contributed component stay private, or does reuse require review? [p2 203]

**RESOLVED [SPEC §11 R2].** Principal: a component clears the security mechanism, then the author chooses community or private. Option A - the private tier exists.
Surfaced on the way out by the P1/P2 reconciliation, and deliberately not settled by either
wave. §8.4h says components use "the same visibility model" as tasks, but D17's task states
(`private | shared | collaborative | rfq_submitted | benchmark | listed`) do not map onto a
component, and §7.1 gives components no column for visibility at all. What transfers is the
*rules* — narrowest by default, widening is a review outcome — not the *values*.

The fork underneath is a product decision, not a schema one:

- **Option A (assumed by both waves):** a three-value ladder with a `private` tier, so a
  contributor can build and use a component in their own tasks without any review.
- **Option B:** review is required before **any** cross-task reuse, which deletes `private`
  entirely. Materially stricter, slower for contributors, and a stronger trust story.

- **Recommend A.** It matches your P1/P3 split — private use in P1, community promotion in P3 —
  and B would move the security review back into the authoring loop, which is the thing that
  rescope just took out of it.

Whichever you pick, §7.1 needs the column and §8.4h needs to name the values it means.

---

## 2. What I have decided, so you do not have to

Adopted as stated assumptions. Say the word on any and I will change it.

- **A1 — Alembic:** reserved revision ids per ticket, every worktree points at the pre-wave
  head, integrator rewrites one line per merge, CI asserts `alembic heads` prints one line.
  Merge order 009 → 007 → 017. [schema]
- **A2 — Migration count:** three, not six. 008 folds into 007's migration; 010 needs none.
- **A3 — `apex-collect` exiting 0 on a failed write is a bug** and gets fixed in 012 rather
  than worked around. Every collect asserts its artifact exists and is non-empty.
- **A4 — Composed images are built out of band**, never as a per-task Dockerfile: Harbor's
  `should_upload_environment_dir()` returns false the moment `environment/Dockerfile` exists,
  which would silently disable the world upload that `stage` consumes. [images]
- **A5 — Cloud Tasks is not adopted.** A durable Postgres queue with `FOR UPDATE SKIP LOCKED`
  and lease tokens already exists; `JobQueue` is unused by the job path. Adding Cloud Tasks
  would be a third implementation trading a transactional enqueue for an HTTP push. [p4]
- **A6 — Exit task is `apex-agents/cw134-aditi-01`** (24 MB environment, 8 criteria, single
  artifact archive), with its digest named after the manifest refresh lands, not before.
- **A7 — Gate exceptions get a taxonomy, not free text**, so "void" can be queried rather
  than grepped.

---

## 3. Corrections to things already said

- The apex agent image is **5.42 GB**, not 20.6. The 20.8 figure is Docker's total disk usage.
  8.9 GB of the content is eleven Python venvs, largely dev tooling duplicated by
  `uv sync --all-extras`.
- The 480 tasks are **clean**. The bug found is in `apex-collect` inside the image.
- The port seam **saved the refactor, not the implementation**. Storage is nearly config-only;
  identity, runner, and meter all need building. `tasks.contributor_id` is
  `FK … ON DELETE RESTRICT` while `users` rows are written only by `testing.py`, so the first
  real login that authors anything fails on a foreign key.
