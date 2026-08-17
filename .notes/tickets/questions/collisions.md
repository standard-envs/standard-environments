# Worktree collision matrix and dispersal plan

Derived from reading all 19 tickets plus the repo. Ownership below is what each ticket's
Scope and Notes sections *actually name*, cross-checked against the files that exist.

---

## 0. Blocker: worktrees are impossible right now

```
git rev-parse HEAD   → fatal: unknown revision
git count-objects -v → count: 0, in-pack: 0
git remote -v        → (empty)
git branch -a        → (empty)
```

**The repo has zero commits and an unborn HEAD on `master`.** `git worktree add` requires a
valid HEAD. Nothing can be dispersed until an initial commit exists. Everything below assumes
Wave 0 (§5) happens first.

Secondary facts that shape the plan:

- **Default branch is `master`**, not `main`. Rename now or every workflow trigger and every
  ticket's language is wrong.
- **`.notes/` is untracked.** The tickets themselves are not in git. If they are not committed
  in Wave 0, each worktree gets a private copy and the `## Review` sections required by the
  definition of done diverge silently.
- **`.ge-data` is 71 GB and `data_dir` defaults to `Path.cwd() / ".ge-data"`**
  (`packages/ge-core/src/ge_core/config.py:32-39`, deliberately not `~/.ge`). Each worktree
  therefore gets its **own** blob store. Isolation is good; the disk bill is not.
- **The Postgres databases `ge` and `ge_test` on localhost:5432 are a single shared resource
  across every worktree.** This is the sharpest non-file collision in the wave.

---

## 1. Collision matrix — shared files

Severity: **H** = concurrent edits will conflict or corrupt; **M** = same file, separable
regions; **L** = additive, mergeable.

### 1a. Alembic migration chain — the #1 hotspot

Current chain is linear with a single head:

```
8e2b3c970659  (initial_schema)
  └─ 8b8404a34103  (split_harbor_digest_from_archive_digest)
       └─ c41f7a9b2d05  (task_provenance)
            └─ e7a2c8b41f36  (environment_images)   ← HEAD
```

| ticket | what it adds to the schema | table |
|---|---|---|
| 005 | `tasks.archive_digest` nullable-with-reason (or a manifest-blob shape) | `tasks` |
| 007 | `tasks.visibility` enum + index; new table `task_shares` | `tasks` |
| 008 | `tasks.forked_from_digest` + index | `tasks` |
| 009 | `validity_gate_results.nop_exceptions`, `oracle_exceptions`, `gate_error`; **regenerates the `passed` generated column** | `validity_gate_results` |
| 012 | `environment_images.contract_version/_checked_at/_ok` + per-verb child table | `environment_images` |
| 013 | `cost_attribution.credential_source` | `cost_attribution` |
| 016 | errored-dimension marker on `trial_rewards` (or adjacent) | `trial_rewards` |
| 017 | `environment_images.image_origin` enum NOT NULL + corpus FK | `environment_images` |
| 018 | build-spec tables (normalized, category B) | new |

**Nine of nineteen tickets append to a single linear chain.** Two worktrees that each write
`down_revision = "e7a2c8b41f36"` produce two alembic heads. Symptoms after merge:
`alembic upgrade head` fails with "Multiple head revisions", `test_migrations.py` fails, and
the session-scoped `migrated_database` fixture fails, taking all 202 `services/*` tests down
at once.

**This does not conflict in git.** Two new files in `migrations/versions/` merge cleanly. The
breakage appears only at runtime, after the merge. That is what makes it the worst one.

Note also: `test_migrations.py` currently emits
`UserWarning: Computed default on validity_gate_results.passed cannot be modified` — on the
exact column 009 rewrites. Whoever takes 009 should expect the round-trip test to need work.

### 1b. `services/api/src/ge_api/db/tables/*`

| file | lines | tickets |
|---|---|---|
| `tasks.py` | 248 | **005, 007, 008, 009** — H |
| `catalog.py` | 457 | **012, 017, 018** — H |
| `harbor.py` | 297 | **013, 016** — M |
| `ledger.py` | 126 | **013** — L |
| `base.py` | — | 007 (`pg_enum`), 008 (`digest_check`), 017 (`pg_enum`) — L, read-mostly |

`tasks.py` is the sharpest single-file case: 007 and 008 edit the `Task` class (the tickets
even say to share one migration), 009 edits `ValidityGateResult` **in the same 248-line
file**, and 005 edits `Task.archive_digest`. Four tickets, one small file.

### 1c. `services/api/src/ge_api/services/ingest.py` — 1,307 lines, four tickets

| ticket | region |
|---|---|
| 003 | `read_dataset_manifest` (:368), a new manifest refresher, `_abort_on_systematic_mismatch` (:892), a `--verify` mode |
| 004 | `ingest_dataset` (:413), `_ingest_one_task` (:545), the `harbor_content_digest` call at :566, the indexed-skip at :585 |
| 006 | no code change nominally, but resumability/idempotency fixes land here |
| 013 | `ingest_job` (:1028), `_classify_trial` (:1144), `_ensure_submission` (:1192) |

003 and 004 edit **overlapping call paths** — 004 changes what `_ingest_one_task` does with a
digest that 003 just made trustworthy. 013 is in a different half of the file (job ingest, not
dataset ingest), so 013-vs-003/004 is **M**, not H. 003-vs-004 is **H** and they are already
dependency-ordered, so serialize.

### 1d. `services/api/src/ge_api/cli.py` — 329 lines, one `build_parser()`, seven tickets

003 (`--verify`), 004 (`--verify-all`), 006 (runs it), 010 (enqueue a gate run), 012
(`image check`), 014 (`job-submit`), 018 (`image compose`).

Every one of them adds a subparser or a flag inside the **single `build_parser()` function at
`:55`**, plus a `_run_*` handler and a `_print_*_report`. Seven-way conflict in one function.
**Severity H, and it is entirely avoidable** — see §5 "land first".

### 1e. `services/api/src/ge_api/testing.py` — 331 lines, the shared-fixture file

| ticket | why it must edit this file |
|---|---|
| **019** | ticket text: make `write_bundle` "the single source" of the shared fixture corpus |
| **009** | `pass_gate` (:291-317) writes `ValidityGateResult` — the table 009 alters. It will break unless updated. |
| **007** | needs a visibility/shares fixture for the five new visibility tests |
| **013** | needs a `cost_attribution` / `credential_source` fixture |
| **005** | `bundle_storage` fixture (:173) is `LocalFileStorage`, whose interface 005 changes |

Five tickets, one file, and it is imported by both `services/api/tests/conftest.py` and
`services/worker/tests/conftest.py` — so a break here takes out 202 tests. **H.**

### 1f. Root build/config files

| file | tickets | severity |
|---|---|---|
| **`pyproject.toml` (root)** | 002 (harbor pin + extra), 011 (`harbor` marker), 019 (markers, addopts, dev deps, ruff per-file-ignores) | **H** |
| **`uv.lock`** (642 KB, generated) | 002, 016, 018, 019 — anything adding a dependency | **H** — unresolvable by hand; must be regenerated by whoever merges last |
| `README.md` | 002 (record the pin), 003 (document the regenerate procedure), 019 (how to run tests) | M |
| `Makefile` / `mise.toml` | 019 creates it; 003, 006, 011, 012, 014, 018 all want a target in it | M |
| `.github/workflows/ci.yml` | 019 creates it; 001 wants the determinism regression in it, 011 wants the harbor marker deselected, 012/018 want docker jobs | M |
| `.gitignore` | 019, possibly 005 (new storage layout) | L |
| `notes/` (does not exist yet) | 003 (procedure), 014 (runbook), 015 (cost record) | L |

### 1g. Test files

| file | lines | tickets | severity |
|---|---|---|---|
| `services/api/tests/test_bundles.py` | 377 | **001** (4 named tests), **002** (harbor conformance + version drift), **019** (kill the hardcoded `/Users/djb/…` path at :292) | **H** |
| `services/api/tests/test_corpus_ingest.py` | 1,172 | **003, 004, 005, 013** | **H** |
| `services/api/tests/test_environment_images.py` | 119 | **012, 017** (018 gets its own `test_image_compose.py`) | M |
| `packages/ge-core/tests/test_local_storage.py` | — | **001, 005** | M |
| `services/api/tests/test_migrations.py` | — | **008**, plus every migration ticket implicitly | M |
| `services/worker/tests/test_ingest.py` | — | **013** | L |
| `services/worker/tests/test_durability.py` | — | **010, 014** | M |
| `packages/ge-criteria/tests/*` | — | **016** | L |
| `cli/tests/*` | — | **011** | L |
| `services/api/tests/` (new visibility/gate test files) | — | 007, 009 | L (new files) |

### 1h. Other source files

| file | tickets | severity |
|---|---|---|
| `services/api/src/ge_api/services/bundles.py` (507) | 001 (reads), 005 (`put_dir` at :372), 009 (`_write_gate` at :444) | M |
| `services/api/src/ge_api/services/images.py` (219) | 012, 017, 018 | **H** |
| `services/api/src/ge_api/services/results.py` (474) | 013, 016 | M |
| `services/api/src/ge_api/routers/tasks.py` (202) | 007 (visibility predicate on every read path), 009/010 (gate outcome on `GET /tasks/{id}`) | **H** |
| `services/api/src/ge_api/schemas.py` (389) | 007, 009, 010, 012, 017 | M |
| `services/worker/src/ge_worker/service.py` (333) | 010 (gate job kind), 014 (submit/resume proofs) | **H** |
| `services/worker/src/ge_worker/store.py` (280) | 010, 014 | M |
| `packages/ge-core/src/ge_core/adapters/local_storage.py` (298) | 001 (reads/pins), 005 (rewrites `_put_dir_sync`) | M |
| `packages/ge-core/src/ge_core/ports/storage.py` (57) | 005 | L |
| `packages/ge-core/src/ge_core/models/task.py` | 009 (`ValidityGateResult.passed` parity) | L |
| `cli/src/ng_cli/main.py` (491) | 011 | L |
| `packages/ge-criteria/src/**` | 016 | L |
| `images/verifier/Dockerfile` | 016; 019 touches `images/verifier/example/tests/*.py` for two lint fixes | L |
| `images/ge-minimal/` (new) | 012 creates it, 018 depends on it | M |
| `packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py` | 019 only if it takes the UP042 lint fix — **recommend it does not** | L |

### 1i. Generated OpenAPI types — a non-collision worth recording

`services/api/scripts/export_openapi.py` exists, but **nothing in `web/` consumes it**.
`web/src/data/client.ts` is 155 lines of fixture stubs with no HTTP call and no generated
types. There is no `mise openapi` equivalent and no generated-types file to conflict over.

So: **zero collisions on generated types this wave** — because the pipeline does not exist.
Tickets 007, 009, 010, 012, 017 all change the API surface and **none of them propagate to
the frontend**, because there is nothing to propagate to. That is a gap, not a conflict, and
it should be its own ticket.

---

## 2. Collision matrix — shared resources (not files)

These do not show up in `git status` and will not be caught by any review.

| resource | contended by | why it hurts |
|---|---|---|
| **Postgres `ge_test` on :5432** | every ticket with a DB test — 005, 007, 008, 009, 010, 012, 013, 014, 015, 016, 017, 018, 019 | One database. `migrated_database` runs `alembic upgrade head` **session-scoped**. Two worktrees running pytest at the same time race on migrations, and two worktrees on *different* migration chains will each try to migrate the other's schema. **Fix: each worktree exports a distinct `GE_API_TEST_DATABASE_URL` (`ge_test_001`, `ge_test_007`, …).** The env var already exists at `services/api/src/ge_api/testing.py:47`. This must be in the worktree setup script, not left to memory. |
| **Postgres `ge` (the dev DB) on :5432** | 003, 006, 013, 014, 015 — all assert via raw `psql -U ge -d ge` | 003 decides the disposition of 294 rows; 006 rewrites all 480; 013 backfills jobs. Any two of these running concurrently make each other's `psql` acceptance output meaningless. **These cannot be parallelised at all.** |
| **`.ge-data` blobs (71 GB today)** | 005, 006 | Per-worktree by default (`cwd/.ge-data`). 006 in its own worktree would build a *second* full store; at today's ~245 MB/task that is >100 GB before 005 lands. **Fix: point both at one store via `GE_DATA_DIR`, and run 005 before 006 — which the dependency graph already requires.** |
| **The external corpus `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks`** | 001, 003, 004, 005, 006, 012, 015, 016 | Referenced by **absolute path**, outside the repo, not in git, and **003 mutates it** (regenerates `dataset.toml`). Every worktree sees the same bytes. 003 changing the manifest changes what 001's digest assertion and 004's sampling see, live, with no merge event. **003 must land alone.** |
| **`/Users/djb/Projects/datasets/harbor` (Harbor checkout)** | 002, 011, 015 | Same shape. 002 pins a version; if it changes the checkout, 001's `test_digest_matches_harbors_own` moves under everyone. |
| **Docker daemon + 20.8 GB images** | 012, 015, 016, 018 | One daemon, one image store. 018 builds composed images; 015 runs a 20.6 GB apex task. Concurrent multi-GB builds will thrash disk and can OOM. Serialize the image-building tickets. |
| **`docs/spike/a1`** | 010 (uses it as the small gate-able task), 015 | Read-only for both. L. |
| **`.notes/tickets/*.md`** | every ticket writes its own `## Review` section | Additive across different files; only conflicts if two agents edit `README.md` in that directory. L, provided `.notes/` is committed in Wave 0. |

---

## 3. Top 3 hotspots, ranked

1. **The alembic chain + `db/tables/tasks.py` + `db/tables/catalog.py`.** Nine tickets append
   migrations to one linear head. Git merges the new files cleanly and the schema breaks at
   runtime. Two clusters fight over one file each: {005, 007, 008, 009} on `tasks.py` and
   {012, 017, 018} on `catalog.py`.
2. **`services/api/src/ge_api/cli.py`'s single `build_parser()`.** Seven tickets add a
   subcommand or flag to one 329-line file with one parser function. Pure, guaranteed,
   repeated merge conflict — and unlike #1 it is trivially preventable.
3. **`services/api/src/ge_api/testing.py` + the shared `ge_test` database.** Five tickets must
   edit the fixture module, and every DB-touching worktree races on one database. A break in
   `testing.py` fails 202 tests across two services at once, and a database race produces
   failures that look like flakes.

Runners-up: root `pyproject.toml` + `uv.lock` (H, unresolvable by hand); the external corpus
that 003 mutates in place while seven other tickets read it.

---

## 4. Cross-repo note

**017 amends `/Users/djb/Projects/studio/.notes/NEXT-GEN/SPEC.md`** ("replace 'one shared
image' with 'one shared image *per corpus*'"). That is a **different repository**, outside
every worktree. The README also flags three other spec amendments owed (003's
manifest-regeneration step, 009's void vocabulary, 013's `credential_source` home). Those
edits cannot go through this repo's PR flow and need an owner and a sequence, or they will be
silently dropped.

---

## 5. Dispersal plan

### Wave 0 — serial, on `master`/`main`, before any worktree exists

Nothing can be parallel until these land. Estimated ~2 hours, one person.

| step | what | why |
|---|---|---|
| 0.1 | `git add -A && git commit` the entire tree, **including `.notes/`**; `git branch -m main`; create the remote and push | worktrees need a HEAD; tickets need to be shared; workflow triggers need a branch name |
| 0.2 | **019-A**: root `Makefile`, root `pyproject.toml` marker block (`docker`/`bigimage`/`corpus`/`harbor`) + `--strict-markers`, root `conftest.py` with the CI-summary hook **and an `alembic heads` single-head guard**, `.github/workflows/ci.yml`, ruff `per-file-ignores` for the UP042 case | every worktree inherits the root build files instead of each rewriting them; the multi-head guard is the insurance for hotspot #1 |
| 0.3 | **Refactor `services/api/src/ge_api/cli.py`** into one module per subcommand (`cli/_dataset.py`, `cli/_job.py`, `cli/_image.py`, …) with `build_parser()` composing registered subparsers | turns hotspot #2 from a seven-way conflict into seven separate files. This is not in any ticket and it should be. ~1 hour, mechanical, no behaviour change, covered by the existing 40 cli tests + `test_corpus_ingest.py` |
| 0.4 | **Publish a migration-slot ledger** (`services/api/migrations/SLOTS.md`): pre-assign each ticket its `revision` id and its `down_revision`, in merge order. Alembic revision ids are arbitrary strings, so this costs nothing and makes nine parallel migrations mergeable | the only mechanism that prevents multiple heads *before* the merge rather than after |
| 0.5 | **Worktree bootstrap script** that exports `GE_API_TEST_DATABASE_URL=…/ge_test_<ticket>` and `GE_DATA_DIR=<shared path>`, and creates the per-worktree test database | the two shared-resource collisions that no reviewer will catch |
| 0.6 | Fix the two `I001` ruff errors in `images/verifier/example/tests/` so the lint gate starts green | a red gate on day one gets ignored on day two |

**Merge order inside Wave 0 is 0.1 → 0.2 → 0.3 → 0.4/0.5/0.6.** 0.3 in particular must be
before dispersal, not after; doing it later means rebasing seven branches.

### Wave 1 — day one, four parallel worktrees

Chosen so no two worktrees share a source file, and only two share the migration chain (with
slots pre-assigned in 0.4).

| worktree | tickets | owns | touches nothing else owns |
|---|---|---|---|
| **W1-digest** | **001** (+ fold in 019-C) | `services/api/tests/test_bundles.py`, `packages/ge-core/tests/test_local_storage.py`, `tests/fixtures/bundles/hello-world/**` | test files only, zero source, zero migrations. Safest ticket in the wave. |
| **W1-schema** | **007 + 008 + 009** as one unit | `db/tables/tasks.py`, one migration (slot A), `services/api/services/visibility.py` (new), `routers/tasks.py`, `services/api/src/ge_api/testing.py`, new test files | the tickets already say 007+008 share a migration; 009 edits the same 248-line file and the same fixture module, so splitting them across worktrees creates the conflict rather than avoiding it |
| **W1-image** | **012** | `db/tables/catalog.py`, `services/images.py`, one migration (slot B), `test_environment_images.py`, `images/ge-minimal/` (new), `cli/_image.py` (new, from 0.3) | disjoint from W1-schema except the chain, which slots resolve |
| **W1-web** | **019-B** | `web/**` only | zero overlap with any Python ticket |

**Do not** start 003, 004, 005, or 006 on day one. They are dependency-blocked on 001 and they
all mutate shared state outside the repo.

**Do not** start 002 on day one even though it looks small: it edits `test_bundles.py` (W1-digest
owns it), root `pyproject.toml`, and `uv.lock`. Run it immediately after W1-digest merges.

### Wave 2 — after Wave 1 merges

| worktree | tickets | gate |
|---|---|---|
| W2-harbor | **002** | needs 001 merged (same test file) |
| W2-manifest | **003** | needs 001; **must run alone** — it mutates the external corpus manifest and the `ge` database in place |
| W2-storage | **005** | needs 001; edits `local_storage.py` + `bundles.py` + a migration (slot C) |
| W2-origin | **017** | needs 012; `catalog.py` + migration (slot D). **Also owns the SPEC.md amendment in the studio repo.** |
| W2-cli-gate | **011** | needs 009 (merged in W1-schema); `cli/src/ng_cli/**` only, plus the `harbor` marker already registered in 0.2 |
| W2-gate-job | **010** | needs 009; `ge_worker/service.py` + `store.py` |

**Serialization inside Wave 2:** 003 alone against the corpus and the `ge` DB. 005 and 003 can
run concurrently *as code* but both want `.ge-data` — 005 must not re-ingest while 003 is
re-indexing. Give 005 a dedicated `GE_DATA_DIR` and keep 003 on the shared one.

**010 and 011 both encode the four §8.4b gate outcomes.** 009 defines the vocabulary; both must
read from it rather than restating it. If they diverge, the divergence merges cleanly and is
found only when someone reads both.

### Wave 3 — strictly serial

`004 → 006 → 013`, one at a time, no exceptions.

- **004** rewrites the same `ingest.py` call path 003 just changed.
- **006** is a full 480-task ingest against the shared `ge` database and the shared blob
  store, measured in tens of minutes. Nothing else may touch either while it runs.
- **013** backfills jobs into the same database and depends on 006's digests resolving.

### Wave 4 — after Wave 3

| worktree | tickets | notes |
|---|---|---|
| W4-worker | **014** | needs 010 + 013; `ge_worker/**` |
| W4-compose | **018** | needs 012 + 017; new `test_image_compose.py`, `catalog.py`, migration slot E, builds images |
| W4-exit | **015** | needs 006, 012, 013, 014. Serial. Runs a 20.6 GB image. Must not overlap with 018's builds. |
| W4-judge | **016** | needs 015; `packages/ge-criteria/**` + `images/verifier/` — genuinely disjoint from everything else, so it can start as soon as 015 produces its first real judge failure |

### What must land on main FIRST — the short list

1. **An initial commit.** Nothing else is possible.
2. **019-A** — root `Makefile`, marker registry, CI workflow, root `conftest.py` with the
   alembic single-head guard.
3. **The `cli.py` subcommand refactor (0.3).** Not in any ticket. Converts the second-worst
   hotspot into a non-issue for seven tickets.
4. **The migration slot ledger (0.4).** Converts the worst hotspot into a mergeable one.
5. **The worktree bootstrap script (0.5)** setting `GE_API_TEST_DATABASE_URL` and
   `GE_DATA_DIR` per worktree.

Items 3, 4, and 5 are not tickets. They are the difference between a parallel wave and a week
of merge archaeology, and they cost about two hours combined.

### Recommended day-one parallel set, stated plainly

After Wave 0: **001 (+019-C), 007+008+009 as one unit, 012, and 019-B.**

That is four worktrees. The README suggests five (001, 007, 009, 012, 019) — I am merging
007/008/009 into one because they share `db/tables/tasks.py`, `testing.py`, and a migration,
and splitting 019 because its root-file half must precede everything and its `web/` half
collides with nothing.
