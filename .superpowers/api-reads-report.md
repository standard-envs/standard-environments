# API dataset reads — report

Branch `feat/api-dataset-reads`, worktree
`/Users/djb/Projects/general-environments/.worktrees/api-dataset-reads`,
five commits off `origin/main` (`723555c`). Not pushed.

| Commit | What |
|---|---|
| `3ab6234` | `GET /tasks/{task_id}/tree` (gap 4) |
| `95d3639` | `GET /datasets`, `/datasets/{id}`, `/datasets/{id}/tasks`, `?dataset_id=` (gaps 1, 2, 3, 6) |
| `3c3461a` | repair of the D17 route canary, which was examining zero routes |
| `e9c18c0` | `GET /tasks/facets` (gap 7) |
| `1f1bfdd` | benchmark trials readable by all, redacted (gap 8) |

Gap 5 (`/tasks/{id}/files/{path}`) and gap 10 (category promotion) are not
implemented, as instructed. Gap 9 is **not implemented and should not be** as
scoped — see "Gap 9" below; it is not a serializer addition.

## D17 declared-routes ledger — what changed

`TASK_READ_ROUTES` in `services/api/tests/test_task_visibility.py` gained three
rows on this branch. Recorded here because the ledger is the durable statement
of how each task-returning route is protected, and two of the three exist only
because the canary was repaired and started finding routes again.

| Row | Why |
|---|---|
| `GET /tasks/{task_id}/tree` | `visible_to` in `services.task_tree.read_task_tree`, applied before any storage read |
| `GET /datasets/{dataset_id}/tasks` | `visible_to` in `list_publication_tasks`, on both the page and the count |
| `PATCH /tasks/{task_id}/visibility` | **Pre-existing route, never declared.** `_own_task` applies `visible_to`, then `set_visibility` is author-only — correctly gated, so this is a missing ledger line rather than a leak. It surfaced only once the canary started examining routes again. |

**The canary itself was dead** (`3c3461a`).
`test_every_task_read_route_applies_visibility` asserts `found - declared` is
empty, and `found` was empty — for *any* app, including one with every read
route unfiltered. FastAPI now wraps each `include_router` in an
`_IncludedRouter` carrying neither `path` nor `response_model`, so iterating
`app.routes` yielded twelve opaque wrappers and zero endpoints. `_routes()`
descends through them and `_carries_task()` is now recursive, which is what
lets it see a `TaskRead` nested two levels down inside
`Page[DatasetTaskRead]`. It examines 9 routes today, all declared, and
`test_the_canary_examines_real_routes` pins that floor so the walker cannot go
quiet again without failing. Full reasoning in concern 1 below.

## What each endpoint returns

Shapes were taken from the UI lane's own wire schemas
(`web/src/data/dataset-client.ts` in `.worktrees/ui-task-browser`), not invented,
so landing these should be a server-side change only. Every field named below is
a column that already existed.

**`GET /datasets`** → `Page[DatasetRead]`, newest first
(`created_at desc, dataset_id desc`; the id breaks the tie because two imports in
one transaction share a timestamp and a non-total order makes pagination drop
rows). Fields: `dataset_id, org, name, version, task_count, license_expression,
source_revision_kind, source_revision_value, created_at`. `org` and `task_count`
come from the legacy `datasets` row via an inner join that cannot drop a
publication — the FK on `(dataset_id, name, version)` is `RESTRICT`.

**`GET /datasets/{dataset_id}`** → `DatasetDetail`, which *extends* `DatasetRead`
so one client model parses both. Adds `manifest_digest, manifest_format,
converter_name, converter_version, converter_source_commit,
converter_mapping_digest, harbor_version, harbor_source_commit, source_upstream,
source_digest, license_source, notices, created_by`, plus `components[]` — the
`canonical_dataset_components` bindings (`app_identity, app_slug, app_version,
component_id, component_digest, layer_manifest_digest`).

**`GET /datasets/{dataset_id}/tasks`** → `Page[DatasetTaskRead]` in `ordinal`
order. Each item carries the membership facts that live only on
`canonical_dataset_tasks` — `ordinal, source_task_id, harbor_name, bundle_path,
bundle_manifest_digest, step_count, criterion_count, dimensions, app_identities,
environment_type, verifier_environment_mode` — and nests the task as
`task: TaskRead`. Nested rather than flattened so the frontend reuses its
existing `taskReadWireSchema` and so a new `TaskRead` field cannot collide with a
membership column of the same name.

**`GET /tasks/{task_id}/tree`** → `{entries, total, limit, offset}`, the same
envelope as `GET /authoring/drafts/{draft_id}/tree` plus `mode`. Entries are
`{path, directory, digest, size_bytes, mode}`, sorted by path, paged under the
draft route's `MAX_TREE_PAGE` (imported from `routers/authoring.py` rather than
restated).

**`?dataset_id=` on `GET /tasks`** — an `EXISTS` on the exact `(task_id, digest)`
pair the publication pins, ANDed with `visible_to` like every other filter.

## Decisions worth your attention

**Membership `total` and `task_count` are allowed to disagree.** `task_count` is
what was published; `total` is what this caller may see. `visible_to` is applied
to both the page and the count, per `services/visibility.py`'s rule — a
predicate on the rows but not the total renders "1-50 of 480" over 12 rows,
which leaks the size of what you are not being shown.

**Publications themselves are not principal-filtered.** Any authenticated
principal reads them. That matches `visible_to`'s `benchmark` disjunct (R25): the
corpus is public because it was curated, and hiding the licence it was published
under from the people entitled to run it would be strange. The two publication
routes therefore `del principal` with the reasoning in the docstring — the
dependency is what makes the route require authentication at all.

**Private component bindings are not exposed.** `canonical_dataset_private_
components` names components deliberately never published to the catalog, and
these routes have no principal-scoped filter that would make showing them safe.
Narrowest safe value; easy to add later behind a rule.

**`mode` is the text spelling (`"0644"`/`"0755"`), not the integer.** JSON has no
octal literal, so `420` would reach the UI and every consumer would have to know
to reformat it. The manifest stores the text form; this returns it verbatim.

**A tarball bundle gets 409, not 404.** `services/gate.py` documents
`archive_digest` as an address, not a format — the store holds either a gzip
tarball (`put_dir`) or a layer manifest (`put_dir_layered`). A tarball has no
tree to page through without extracting it, so the route refuses rather than
falling back to the expensive path. 404 is specifically wrong here because the
UI's `proposedJson` reads 404/405/501 as "route not deployed": one old bundle
would report a whole missing feature.

**Nothing is materialised for the tree.** `services/task_tree.py` reads one
object and decodes it. `task_workspace.read_task_workspace` extracts the whole
bundle because it needs file *contents*; the tree needs only what the manifest
already says, which is what keeps 480 tasks cheap to browse.

## Round 2 — gaps 7, 8, 9

### Gap 7 — `GET /tasks/facets?field=domain`

Returns `{field, values: [{value, count}], total}`, ranked by count then value
(count alone is not a total order, so equal-sized sectors would swap places
between identical requests).

`field` is a **closed enum**, not a column name: the value reaches a `GROUP BY`,
so free text would be an injection surface and an enumeration one — a caller
tallying `contributor_id` reads the shape of everyone's estate off the counts.
`domain` and `difficulty` are the members; both are already `?`-filterable on
`GET /tasks` and both are low-cardinality, which is what makes a facet chip
useful.

**Scoped to `benchmark` visibility, not to `visible_to`.** A sector index is a
statement about the shared corpus; folding in the caller's own private drafts
would make two people disagree about how many tasks a sector has. `visible_to`
is ANDed anyway — redundant today because `benchmark` is public to everyone
(R25), and there so this narrows automatically if that disjunct ever narrows,
rather than becoming the one read path that forgot. There is a test asserting
two different principals get byte-identical tallies.

`total` counts every task in scope including those with a null facet value, so
`total` and the sum of `values[].count` may differ and the gap is exactly the
tasks with no value. Superseded versions are excluded, matching `GET /tasks`'s
default — a chip reading 42 that filters to 37 rows is a bug report waiting to
happen, and one test walks every reported value back through `?domain=` and
asserts the two totals agree.

**Route-ordering trap, handled.** `/tasks/facets` is registered *before*
`/tasks/{task_id}`. FastAPI matches in registration order, so with the UUID
route first the literal path is swallowed and 422s on a path that exists. A
test exists whose only job is to fail if that ordering is reversed.

### Gap 8 — benchmark trials readable by all, with a redaction I decided

`trial_visible_to(principal)` in `services/visibility.py` is the rule: your own
trials, plus every trial of a `benchmark`-visible task. An `EXISTS` on `tasks`
rather than a join, so a trial is not multiplied and `count()` stays right.
`Trial.task_id` is nullable — a trial can run a bundle we never indexed — and
`EXISTS` matches nothing for null, which is the safe direction; an outer join
would have made every unindexed trial public. The predicate reads
`tasks.visibility` live, so demoting a task withdraws its trials in the same
act; a test flips a task to private mid-test and asserts the 200 becomes a 404.

`_get_visible_trial` now applies the same predicate in its `WHERE` rather than
re-stating ownership after a `session.get`, so the list and the detail cannot
disagree about what is readable. `/trials/{id}/rewards` shares that helper and
therefore moved with it; there is a test pinning that.

**The decision you should look at.** The ruling names what is readable —
"scores, costs, agent/model metadata, and trajectory where one exists". Three
fields on a trial are none of those and I withhold them from non-owners
(`redacted: true`, a new additive boolean on `TrialRead`):

- **`trial_uri`** is an absolute `file:///` path into the machine that ran the
  trial. This is not hypothetical: the checked-in fixture at
  `services/api/tests/data/harbor_job_partial/world416-bb-01__Foh4o2N/result.json`
  reads `file:///Users/djb/Projects/datasets/jobs/...`. Widening the route
  unredacted publishes an operator's username and directory layout to every
  authenticated caller.
- **`harbor_payload`** embeds that same URI plus `config.trials_dir` and the
  full agent configuration. `ge_core.scrubber` masks *credentials by shape* —
  it does not touch paths, usernames, or config, and was never meant to.
- **`submitted_by`** turns a leaderboard into an activity feed.

Everything the ruling asks for survives: rewards, `cost_usd`, token counts,
`agent_name`, `model_name`, `model_provider`, timings, `exception_type`, and
the digests that join the trial back to its task. Admins read unredacted, as
they do everywhere else in `services/visibility.py`. One test asserts
`"/Users/"` appears nowhere in a stranger's response body under any field name,
so a field added later that reintroduces the path fails without anyone
remembering to extend `REDACTED_FIELDS`.

**If you want the raw payload public, that is a one-line revert** — drop the
`if not detail.redacted:` guard in `get_trial` — but I would not make that call
silently on your behalf.

### Gap 9 — not a serializer addition; deliberately not built

Your condition was "only if it is a small serializer addition over data already
stored". It is not, and here is the check rather than the assertion:

The ATIF trajectory is **not in the database**. `trials.harbor_payload` is the
Harbor `TrialResult` document and carries no transcript steps. The authoritative
trajectory is a file on the API host's disk, reached by
`services/trial_stream.py:resolve_trial_stream` →
`JobSubmission.output_dir` → `safe_trial_directory()` → `read_meta()` →
`read_authoritative()`. Adding it to `GET /trials/{id}` therefore means:

1. filesystem I/O in a detail endpoint that currently does none;
2. a *second* authorization path — `_may_read_job_stream` has draft-based rules
   that are not `trial_visible_to`, and the two would need reconciling before
   a benchmark viewer could reach a trajectory at all;
3. handling the case where the directory is simply absent, which is every
   trial ingested from another machine.

That is a ticket, not a field. `GET /trials/{trial_id}/stream` already serves
the trajectory over SSE for callers its own rules admit, so the data is not
unreachable today — it is unreachable *for this new class of reader*, and
deciding what a benchmark viewer may see of someone else's transcript is the
same disclosure question as the redaction above, one level deeper.

## The blurring concern, closed

Both gap-3 and gap-6 tests stage **two** publications, because a fixture with one
cannot distinguish a working filter from a filter that ignores its argument.
`test_membership_is_scoped_to_its_own_publication` and
`test_tasks_filter_by_dataset_id` both assert the two id sets are disjoint.

## Verification

Focused runs only; `make check` and the full suite were not run, per instruction.
Isolated database `ge_test_api_reads_195910`, created with `createdb`, never
dropped.

```
$ uv run pytest services/api/tests/test_trial_visibility_api.py \
    services/api/tests/test_task_facets_api.py \
    services/api/tests/test_dataset_reads_api.py \
    services/api/tests/test_task_tree_api.py \
    services/api/tests/test_task_visibility.py \
    services/api/tests/test_diagnostics.py -q
129 passed in 7.35s

$ uv run pytest services/api/tests/test_jobs_api.py \
    services/api/tests/test_corpus_ingest.py \
    services/api/tests/test_review_pipeline.py \
    services/api/tests/test_task_storage_authorization.py -q
201 passed in 28.27s

$ uv run pytest services/api/tests/test_constraints.py \
    services/api/tests/test_reward_details.py \
    services/api/tests/test_trial_stream.py \
    services/api/tests/test_startup.py ... -q
97 passed in 6.03s

$ uv run pytest services/api/tests/test_authoring_api.py \
    services/api/tests/test_task_workspace.py -q
35 passed in 7.96s

$ uv run ruff format --check services/api/src/ge_api ...        80 files already formatted
$ uv run ruff check services/api/src/ge_api services/api/tests  All checks passed!
$ uv run mypy services/api/src                                  Success: no issues found in 79 source files
$ uv run python services/api/scripts/export_openapi.py --check   openapi.json is up to date
```

The `test_jobs_api` / `test_corpus_ingest` / `test_review_pipeline` run is there
specifically because gap 8 widened a read rule other suites depend on; 201
passing is the evidence that widening broke nothing.

New tests: **17** `test_dataset_reads_api.py`, **10** `test_task_tree_api.py`,
**10** `test_task_facets_api.py`, **15** `test_trial_visibility_api.py`, **1**
`test_task_visibility.py` (canary liveness) — **53 total**. LOC excluding the
regenerated `openapi.json`: **+2665 / −36**.

**RED→GREEN, both rounds.** Round 1: implementation stashed, **20 of 27
failed**. Round 2: **17 of 25 failed**. In both rounds the tests that still
passed are the ones asserting 404 or an empty result — a missing route also
404s, so those are weak by construction rather than by accident, and each is
paired with a positive assertion in the same file. Restoring the implementation
returned every one to green.

## Concerns

1. **The D17 route canary had been dead, and I fixed it rather than deferring.**
   `test_every_task_read_route_applies_visibility` asserts `found - declared` is
   empty; `found` was empty, for *any* app, including one with every read route
   unfiltered. FastAPI now wraps each `include_router` in an `_IncludedRouter`
   carrying no `path` or `response_model`, so iterating `app.routes` yielded
   twelve opaque wrappers and no endpoints. It is now walking 9 routes, all
   declared. I judged this inside scope because my two new ledger declarations
   were otherwise decorative — I would have been claiming coverage that did not
   exist. Turning it back on surfaced one genuinely undeclared route, `PATCH
   /tasks/{task_id}/visibility`, which **is** correctly gated (`_own_task`
   applies `visible_to`, then the service is author-only) — a missing ledger
   line, not a leak. This is a shared test file; if another lane is editing it,
   this commit is a clean revert on its own.

2. **`routers/tasks.py` now imports from `routers/authoring.py`** for
   `MAX_TREE_PAGE`. Router-to-router is slightly odd, and I chose it over a
   second literal of `500`; `authoring` does not import `tasks`, so there is no
   cycle today. If you would rather, the constant belongs in
   `services/authoring.py` beside `MAX_TREE_ENTRIES` and `MAX_MANIFEST_BYTES` —
   that is a two-line move I left alone because it touches a file this ticket
   does not own.

3. **Deferred constraint triggers do not fire in these tests.** The suite's
   session runs inside a transaction that is rolled back, and `DEFERRABLE
   INITIALLY DEFERRED` triggers fire at commit. My fixtures are therefore valid
   by construction (dense zero-based ordinals matching `datasets.task_count`, a
   real approved `CatalogApp` + `RegistryComponent` behind the one component
   binding) rather than validated by the database. `test_harbor_dataset_
   constraints.py` owns the trigger behaviour itself.

4. **A private member is only expressible with `contributed` provenance.**
   `tasks_visibility_guard()` rewrites `visibility` to `benchmark` on insert for
   anything `benchmark_reference` (R25), so the two visibility tests use
   `contributed`. Membership imposes no provenance — the FK is on `(task_id,
   task_digest)` alone — so this is a state the schema permits even though no
   import produces it. Worth knowing: it means a real published corpus can never
   have an invisible member, and the `visible_to` filter on gap 3 is
   defence-in-depth rather than a case production hits.

5. **Fixtures are direct inserts, not `harbor_dataset_test_support`.** That
   module runs the real importer against a real on-disk tree, which is right for
   testing the publisher and heavy for testing a `SELECT`. The rows are the shape
   the publisher writes; if the publisher's shape drifts, these tests will not
   notice — `test_harbor_dataset_publish_isolation` is what covers that.

6. **I redacted three fields the ruling did not mention, on my own judgement.**
   See gap 8 above. `trial_uri` publishes the operator's home directory and
   `harbor_payload` embeds it plus the run config; the scrubber does not touch
   either. I judged "readable by all authenticated users" to be a decision about
   *results*, not about the machine that produced them, and implemented the
   narrow reading. It is a one-line revert if you disagree, and it is the single
   thing in this branch I would most want a second opinion on.

7. **The route canary cannot see aggregate leaks.** `GET /tasks/facets` returns
   counts, not task rows, so `_task_bearing_routes` will never flag it however
   the ledger is written — yet a facet scoped wrongly would disclose the
   *existence* of private tasks through the numbers alone. I scoped it to
   `benchmark` and tested that a private task does not move the tally, but the
   structural guard does not cover this class and someone should know that
   before adding a second aggregate endpoint.

8. **`GET /trials` ranking still is not popularity.** Gap 8 makes trial counts
   per task readable, which is what the UI needs to rank benchmarks by how often
   they have been run — but nothing aggregates it yet. A client ranks by issuing
   `?task_id=` per task, which is N requests. If the brief's "most popular"
   ranking is wanted server-side, that is a facet-shaped endpoint over `trials`
   and a natural gap 11.

9. **No review has run on this diff.** Per your instruction, no subagents, Devin,
   or Codex were dispatched. The repo's rule 6 sequence is therefore incomplete
   at the independent-review step; everything before it (focused tests with real
   output, lint, types, openapi gate) is done.
