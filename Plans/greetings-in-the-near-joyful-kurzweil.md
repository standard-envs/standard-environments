# Per-ticket plans — full board (planning session 2026-08-27)

## Context

The functional board (tickets 128–139) accumulated through live pairing;
the principal called a halt to one-off fixes and required an extensive
planning session covering EVERY ticket, each ticket becoming its own
complete plan, before any dispatch. PR 101 (the wave re-land) sits in
review — Devin returned 5 findings — and merges only by the principal.
Three Explore surveys of the repo are in flight; their inventories fill the
per-ticket plans below.

## Principal rulings captured this session (2026-08-27)

1. **Run visibility**: ALL successful runs are public, and ALL runs on an
   open benchmark are public (including in-progress/errored on open
   benchmarks). Principal has more items to tack on — §Visibility below
   stays open for them.
2. **Submit gate**: HARD gate — an authored task cannot be submitted
   without passing all tests INCLUDING the analyze function ("that would
   be wild wild west"). Analyze is therefore in the submit path, which
   makes the verifier-image rebuild (138.D) a dependency of the authoring
   lifecycle, not just of agy judging.
3. **Verifier-image rebuild**: wave 1, its own lane.
4. **Wave 1**: 139 Runs (API+web), 137 Streaming UI, 135 Gate panel +
   backfill, 136 Test audit — all in parallel, each agent in its own
   worktree (confirmed as the standing mechanism), plus 138.D image lane.

## Step 0 (pre-wave): PR 101 review fixes

Devin's five findings on the re-land:
1. REAL — `trials` query key omits `devUserId` though the fetch is
   identity-scoped (web/src/data/hooks.ts:689): stale cross-identity cache
   after switching identity. Fix: key on (taskId, devUserId).
2. CHECK — `is_openrouter_judge_route` rejects uppercase model ids; verify
   live catalog slugs are all-lowercase; if any uppercase exists, widen the
   shape (job_env.py + migration pattern + DB CHECK together).
3. INFO — four-layer duplication consistency note (by design; 138.B doc).
4. INFO — codex catalog size bound checks after full read (acceptable).
5. INFO — preview queries identity-independent (harmless, by design).

These land as one small commit on the PR branch after plan approval,
before wave dispatch.

## Per-ticket plans

### 139 — Runs surface (survey-grounded)

**Context.** Round-2's core: runs invisible after leaving the task page,
errored runs vanish, no global activity, no table. Survey facts that shape
the plan: no list-of-jobs endpoint exists (`/jobs` has only POST, /active
one-task-one-user, /{id}, /cancel); `JobSubmissionRead.last_error` is
already on the wire but agent/model live only in `harbor_job_config` JSONB;
the `Job` stats table (db/tables/harbor.py:101 — n_total/completed/errored,
cost) is the natural per-run aggregate and nothing serves it; job kinds
share one table so `kind == "harbor_run"` must filter out gate/image jobs;
`_read()` does per-row filesystem work (list_live_streams) and cannot be
reused for pages; trial visibility is ALREADY own-OR-benchmark with a
redaction projection (services/visibility.py:97, trial_projection.py) —
matching the principal's public-runs ruling; there is no composable
`job_visible_to` predicate (visibility is imperative ifs in two routes);
no router anywhere has a sort param; stream reads authorize
submitter-or-admin only (services/trial_stream.py:80), so global running
rows stay activity-only without a deliberate new rule.

**API lane (139-A).**
1. New `services/runs.py` + `routers/runs.py`:
   - `GET /runs`: `job_submissions` (kind=harbor_run) LEFT JOIN `Job`
     stats + task (name/org/dataset membership via
     `dataset_membership_filter`, services/dataset_reads.py:209) + best
     reward per trial (`trial_rewards`). Promote agent/model by extracting
     from `harbor_job_config["agents"]` at read time into the projection
     (no migration in this wave; a generated column is a later
     optimization). Filters: status, task_id, dataset (benchmark), agent,
     since; sort: submitted_at|status|reward (first sort params in the
     API — pattern documented); `Page[T]`; `settings.max_page_size` clamp.
   - Introduce `job_visible_to(principal)` as a composable predicate
     encoding the ruling: own jobs always; jobs on benchmark-visibility
     tasks always (any status); jobs on non-benchmark tasks visible to
     others only when succeeded (public-on-success). Non-owner rows pass
     through a job redaction projection (mirror trial_projection): withhold
     `last_error`, `external_ref`, `env`, `estimated_usd`, and any
     harbor_job_config-derived path material for strangers.
   - `GET /runs/active`: same predicate, status in (pending, running) —
     replaces nothing; /jobs/active stays for the workbench resolver.
   - NO live_trial_ids in list rows (that is `_read()`'s per-row FS scan);
     a row links to `GET /jobs/{id}` for the one-job detail when
     re-entering own runs.
2. Fix en-route bug: `GET /trials` list gains rewards (either embed
   best-reward in TrialRead list projection or a `rewards=summary` param) —
   this un-breaks the task page reward column and the "running" mislabel
   (hooks.ts:660-690 heuristic).
3. Tests: `test_runs_surface.py` — visibility matrix (own errored visible;
   stranger errored on authored task invisible; anything on benchmark task
   visible; succeeded authored-task run visible to strangers redacted),
   filters/sort/paging, kind exclusion (gate jobs never listed), count
   uses the same predicate as rows.
4. `openapi.json` regenerated.

**Web lane (139-B).**
1. Nav: add "Runs" to `lib/nav.ts` NAV (auto-propagates to app-shell,
   route-stub, command palette per the nav conventions). The benchmark
   detail's "results" TAB is renamed/replaced by the live runs view fed
   from `GET /runs?dataset=...` — killing its snapshot-only source
   (benchmark-results.tsx reads the bundled corpus today).
2. `/runs` page: the principal's aggregation — benchmark → task → runs,
   in-progress first; own runs table (searchable/filterable/sortable via
   the server params); errored rows show `last_error`; row click:
   own live run → `/tasks/{taskId}` (the workbench re-enters via its
   existing /jobs/active resolver), ingested trial → `/trials/{id}`,
   stranger running run → activity row, no link (stream authz).
3. `client.ts`/`hooks.ts`: `fetchRuns`/`useRuns` following the zod
   wire→camel conventions; new resource key is NOT added to the module
   ResourceMap (this is a page, not a module) — keeps the closed registry
   closed.
4. Update the stale own-trials-only copy (task-inspector.tsx:343 and
   dataset-client.ts:756 comment) to the real visibility rule.
5. Kill `apiListingIsOwnTrialsOnly` empty-list inference (it conflates
   "no rows" with "hidden rows").

**Verification.** API: curl transcripts for the visibility matrix; pytest
suite. Web: vitest for table controls + nav; live check in dev against
real runs from tonight (jobs 3990fc52 etc. must appear with their errors).

**Absorbs** 128-item-10 (run activity per task: the task page runs column
switches to `GET /runs?task_id=`, corpus half stays until parity).

### 137 — Streaming UI half + traces (survey-grounded)

**Context.** The worker's raw-tail floor landed; the web still treats
non-codex streams as failures and hides raw text. Survey facts: raw steps
`{source:"agent", message}` already pass the wire schema (trial-stream.ts
stepSchema) but project to `kind:"think"` — filtered out by
trialReviewLayout's `showThinking:false`, truncated/unexpandable elsewhere
(no payload); `unsupported`/`degraded`/terminal-without-trajectory all
append `kind:"error"` steps AND set transcript status "error"
(hooks.ts:1007-1079) — the ✗; a stream error, an ungraded trial
(fetchGrade throw), or an unstarted trial each wipe the whole page
(trial-review.tsx:50 via useWorkspace.error); ingested trials render zero
steps because fetchTranscript returns `steps: []` while the full ATIF
trajectory sits unread in `TrialDetail.harbor_payload`; no endpoint serves
any trial file (agent transcript, harbor.log, verifier reward-details —
`artifacts_digest` is a dead column); verifier-panel/trajectory-viewer are
wired only to the vendored corpus route.

**Plan (one web-lane agent + one small API slice).**
1. **Raw steps render properly**: project `source:"agent"` text steps to a
   new `TranscriptStep` kind `"output"` — rendered `whitespace-pre-wrap`,
   expandable (payload = full chunk, reusing the existing `<pre>` payload
   block), never filtered by `showThinking`, redaction already applied
   (hooks.ts:1201 scrub stays).
2. **Stream gaps stop being errors**: `degraded` renders a neutral notice
   row (tone warn, no ✗) and keeps status "running"; the `unsupported`
   branch is deleted client-side (worker no longer emits it; an old stream
   that still does gets the same neutral "stream ended" treatment);
   terminal-without-trajectory becomes an info row, status from the job,
   not the gap.
3. **The page never wipes for partial data**: trial-review renders
   per-panel absence — grade missing → grade panel shows "not graded";
   transcript unstarted → header + queued state; only a failed TASK load
   wipes. (useWorkspace.error narrows to task/identity errors.)
4. **Ingested trajectory renders**: project `TrialDetail.harbor_payload`'s
   ATIF trajectory through the existing transcriptFromAtif path when
   the trial is ingested — "even if it doesnt grade it should show the
   trajectory" lands with zero new storage.
5. **Traces API (small, mine or the same agent)**: `GET
   /trials/{id}/artifacts` (list) + `/artifacts/{name}` (fetch, bounded,
   scrubbed) serving the known set — agent/<agent>.txt, harbor.log,
   verifier/reward-details.json — via a hardened path reader modeled on
   live_trajectory's O_NOFOLLOW/size-cap discipline, resolved from the
   job's output_dir. Authz v1: submitter-or-admin (same as stream);
   visibility widening is a later ruling. Trial page gets a Traces list,
   rows clickable.
6. **verifier-panel on the live trial page**: mount it in
   trialReviewLayout fed by `verifier` built from `/trials/{id}/rewards` +
   reward-details (via 5); gate half hidden there (showGate false).

**Verification**: run an antigravity/openrouter task live — transcript
streams as readable text with no ✗; kill a judge credential to produce an
ungraded trial — trajectory still renders, grade panel says not-graded;
traces listed and fetchable with real curl output.

### PR 101 carry (from this survey, fold into step 0 fixes or 137 lane)
- `useWorkspace` status heuristic mislabels API rows "running" (fixed by
  139-A.2 rewards-on-list).
- `active_live_trial_ids` parsed and dropped — either consume (draft
  workbench live view) or stop parsing; decide in 131 phase 2.
- LIVE BUG (step 0): web `gateWireSchema.gate_error` enum knows 4 values;
  the server emits 9 (`GateError`) — any real gate error throws the zod
  parse and kills the task detail load. Fix: mirror the server enum (or
  accept string + display map).

## Rulings round 3 (principal, 2026-08-27)

9. Analyze = ALL Harbor analyze phases (check as the gate rung; analyze
   as post-run trial reports).
10. Domain fallback = the benchmark name.
11. No gate backfill sweep — users trigger gates via the first-run
    buttons; on-platform testing by usage.
12. Gate "outcome" field (the single passing/failing/pending verdict the
    server currently computes from all checks): principal didn't recall
    it; DEFAULT taken = keep it on the wire as derived data, demote it in
    the UI to per-check facts. Flag for an explicit ruling if he wants it
    ripped out entirely.

## Wave 1 dispatch (on plan approval)

Six worktree agents, Opus, collision matrix from the master plan:
1. 139-A Runs API   2. 139-B Runs web   3. 137 streaming UI + traces
4. 135 gate panel + check-rung   5. 136 test audit   6. 138.D image parity
Step 0 fixes (PR 101 findings + gate_error enum) land first as one commit
by the controller. 138.A catalogs, 130/134 importer, 138.E follow as
wave 2. 131/133 stay research-first.

## Rulings round 4 (principal, 2026-08-27, PR 102 review)

13. Run attribution is public: `submitted_by` stays on a stranger's view of
    a public run row (leaderboard-style), and the `submitted_by` filter may
    name anyone. The trial projection's redaction of `submitted_by`
    predates public runs; reconciling trials toward attribution is a
    follow-up decision, not assumed.

## Rulings round 2 (principal, 2026-08-27)

5. Public run rows are FULLY public (error text and cost included) on
   public runs; the runs table must be filterable (his note).
6. Benchmark Results tab: replaced immediately by the live Runs view;
   snapshot leaderboard retires.
7. Traces follow run visibility — public runs expose scrubbed traces.
8. Raw agent output renders as a terminal-style monospace pane; structured
   agents keep step rows.

### 135 — Gate rethink (survey-grounded)

**Context.** Survey facts: the whole ladder lives in services/gate.py
(enqueue idempotent per rung, oracle chained via _should_climb, void
taxonomy in _read_rung); analyze ALREADY WORKS for drafts
(services/draft_quality.py + services/quality.py wrapping pinned
harbor.analyze) but record_gate_result never sets quality_check_passed on
TASKS — so GateOutcome.PASSING is unreachable and the workbench's
gatePassed (authoring-client gateChecks: schema/canary + nop + oracle +
quality) permanently blocks Submit for every task; a batch engine exists
only as CLI `ge-api gate --all` (_run_gate_all: SKIP LOCKED sweep,
per-task refusals, cost cap) with no HTTP/mise caller and only --org
scoping; the verifier-panel module renders gates only on the corpus
/bench route from static gates.json — the live task page uses
GateIndicator chips instead; canary/schema are ingest-time facts from
parse_bundle.

**Plan.**
1. **Analyze for tasks — ALL Harbor phases (principal ruling, round 3)**:
   Harbor's analyze module has two phases and both get wired:
   (a) **check** (harbor.analyze.checker + check-task-template): the task
   validity rung — joins the task gate ladder (nop → oracle → check),
   reusing the draft quality machinery (services/quality.py) that already
   wraps it; records into validity_gate_results.quality_check_*. This is
   the hard submit gate's missing conjunct — after it, gate_passed is
   honestly reachable.
   (b) **analyze** (harbor.analyze.analyzer + analyze-task-template,
   AnalyzeReport over completed trial dirs): post-run analysis offered on
   completed runs — its report becomes a per-run artifact surfaced with
   the trial (feeds 137's traces/trial view). Not a gate conjunct; a
   quality lens on real runs.
   In-container needs verified per phase: whichever judge each phase's
   wrapper uses must exist in the verifier image (codex/claude are baked;
   agy waits on 138.D).
2. **Panel: per-check facts**: the task page gains a gate panel showing
   each fact (schema, canary as provenance-info not pass/fail, nop,
   oracle, analyze) with its own state + first-run buttons per the
   existing rules (buttons only when never run; analyze always
   offerable). The singular `outcome` field stays on the wire (derived,
   history rows already store it) but the UI stops leading with it.
   Retiring it from the wire is a later cleanup, not this wave (too many
   consumers: submission_eligibility, review, bundles, cli).
3. **Wire drift fix** (step 0): gate_error enum mirror.
4. **No backfill sweep (principal ruling, round 3)**: benchmark tasks get
   their gates when users press the first-run gate buttons ("when they
   run a task.. will be a good on platform test") — the existing
   first-run-only nop/oracle buttons + the benchmark-task gate carve-out
   ARE the mechanism. The CLI sweep stays unused; no mise task, no HTTP
   endpoint.
5. **Run-before-submit status**: deferred to 131 phase 2 lifecycle (the
   status design), but the submit HARD gate conjunct (has ≥1 recorded
   run + gate incl. analyze passed) can land API-side once analyze
   exists.

### 138.A — Catalog unification (survey-grounded)

**Context.** Four enumerators, four caching stories, two response shapes,
two endpoints; three copies of the agy list; codex static-2 (settings)
vs live-7 (judges router); six ad-hoc reason strings while
CatalogUnavailableReason enum exists in the ModelGateway port; roster
merge is a 200-line if/elif in services/agents.py.

**Plan.** Implement `ModelGateway` per provider behind ONE catalog
service (ge_core adapters): openrouter (existing DirectOpenRouterGateway
as-is), codex (subprocess enumerator moved out of the router, same
TTL/kill discipline), agy (AGY_MODELS-backed, single source — settings
default and migration lists derive from it or assert against it), claude
(static probed set). One `ModelCatalog` shape everywhere (the port's),
freshness/reasons from the port enums. `/judges/models` and the roster
derivation in services/agents.py both consume the service;
`credential_model_catalogs` settings shrink to non-enumerable providers
only (codex's static 2 dies — run-side codex becomes live 7). Web: one
catalog fetch path; workbench JUDGE_SOURCES keeps only source metadata
(labels/providers), zero model data. Tests: parity test that /judges and
roster serve identical model sets per provider.

**Forward-compat seam (principal, 2026-08-27, during PR 101 review):** the
per-provider if-chain in `is_approved_job_env_selector` was replaced by a
declarative registry — `SHAPED_JUDGE_MODELS` (judge → shape predicate) plus
a `_SELECTOR_SHAPES` table — so a new provider is a row, not a branch.
138.A extends the same move to the remaining per-provider surfaces: the DB
CHECK/trigger derivation, `JUDGE_MODEL_VALUES` frozen sets, and the
ModelGateway adapters all keyed off ONE provider table, migrations
asserting against it rather than restating it.

**Principal sharpening (2026-08-27): the provider record's axes.** The
abstraction must cover ALL access modes in one shape, not per-provider
one-offs. Each provider row declares: access mode (subscription/membership
CLI — codex, claude, agy — vs API key — openrouter), credential provider +
kinds, catalog source (live-enumerated / frozen-probed / shape-admitted),
admission rule, and which surfaces consume it (run-side agents, judge-side,
or both). Everything downstream — settings catalogs, web JUDGE_SOURCES,
/judges/models, roster derivation, DB CHECKs — derives from these rows.
Test: adding a provider touches exactly one row plus its adapter.

### 130 — Domain categorization (survey-grounded)

**Context.** One writer: parse_bundle in services/bundles.py —
`_first_str(metadata.domain, metadata.category, profile.domain)`.
agencybench ships `[metadata] upstream_domain = "Backend"` (+ keywords)
which is NOT in the candidate list — that alone explains uncategorized;
apex already works (domain = "Management Consulting").

**Plan.** (a) Add `upstream_domain` to the candidate chain (order:
domain > category > upstream_domain > profile.domain); (b) fallback when
none: the benchmark family name — pending principal ruling below; (c)
backfill = alembic DATA migration following 017's add-backfill pattern
(re-parse stored task.toml metadata already in bundle rows? verify the
metadata is retrievable server-side; else CLI sweep re-reading the
dataset root); (d) UI unchanged (renders whatever the field says).

### 134 — License (survey-grounded)

**Context.** Hardcoded `license_expression="UNKNOWN"` in
harbor_dataset_curate.py:1080; DB CHECK + ProvenanceRecord both enforce
non-UNKNOWN ⇒ real https/urn source; no LICENSE files in dataset roots;
agencybench README prose states MIT + HF source; apex README names repo
but no license line.

**Plan.** (a) Curate reads an explicit `license` field from
portfolio.toml when present (add it to our two portfolios with sourced
values: agencybench MIT + HF URL; apex needs the principal/beast to name
its license) — prose-parsing READMEs is refused as evidence-fragile; the
portfolio is the curated place to state it with its source URL. (b)
Backfill the two dataset rows in a data migration once values are known.
(c) UI half: hide the license chip when UNKNOWN (benchmark-detail.tsx
provenance panel; verify the card chip location — survey found it only
in test fixtures).

### 136 — Test audit (already findings-driven)

Lanes: (1) r4b rotation flake root-cause; (2) contention isolation for
the parallel-only failure class (per-worker tmp/db/docker resources);
(3) tautology sweep; (4) impacted-test selection + full suite in CI when
minutes return. Independent agent, tests/conftest only.

### 138.D — Verifier image parity

As planned pre-session plus ruling 2's weight: rebuild from the fork tree
carrying agy registration + agentjudge-reference fix; bake agy CLI
pinned; parity test (container known_agents == host registry) at build +
worker startup; new image tag; antigravity OAuth transport design doc.
Evidence sources on disk: /Volumes/datasets/docs/upstream-prs/.

### 138.E — Deploy choreography

Registry fingerprint (hash of selector surface) in worker heartbeat; API
compares; UI chip "worker behind — restart before judged runs". Small.

### 131 / 133 — Authoring (research-first, unchanged)

Phase 1 Harbor task-shape inventory completes before any build; phase 2
spec comes back to the principal; 133 gets a read-only gap-matrix agent
(app_selection/image_compose vs MCP-repo needs) after 131 phase 1.

### 128 remainder

Item 8 (page-size dropdown) small standalone; item 10 absorbed by 139;
item 11 (task 404) waits for the failing URL.
