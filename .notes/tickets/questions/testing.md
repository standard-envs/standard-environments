# 019 — Test suite and CI: question harvest

Scope: ticket 019 only. No implementation. Everything below is verified against the repo as
it stands at 2026-08-17 18:0x, not read off the ticket.

---

## 0. Verified current state

Run from `/Users/djb/Projects/general-environments`.

### Python suites — green, and faster than anyone assumed

```
uv run pytest -q
539 passed, 1 warning in 16.98s
```

Per workspace member:

| path | tests | time |
|---|---|---|
| `packages/ge-core/tests` | 69 | 0.50s |
| `packages/ge-criteria/tests` | 220 | 1.50s |
| `packages/ge-adapter-apex/tests` | 8 | 0.15s |
| `services/api/tests` | 163 | 12.73s |
| `services/worker/tests` | 39 | 1.57s |
| `cli/tests` | 40 | 0.92s |
| **total** | **539** | **~17s** |

The per-suite numbers sum exactly to the full-run number, so there is no cross-suite fixture
coupling to untangle. The whole Python suite is a 17-second job. Any CI design that treats it
as expensive is over-engineering.

**Correction to the ticket:** it says "24 suites". There are **25 test files** and **539 test
functions**. Not important, but "24 suites" is not a number anyone should cite.

### The suite is green *only because of this machine*

`0 skipped` is the dangerous part. There are four skip gates and **all four are false locally**,
so nobody has ever seen this suite run in a CI-shaped environment:

| gate | file | condition | on this box | in CI |
|---|---|---|---|---|
| poppler | `packages/ge-criteria/tests/test_images.py:55` | `shutil.which("pdftoppm") is None` | installed → runs | absent → **silent skip** |
| docker | `services/api/tests/test_environment_images.py:26` | `shutil.which("docker") is None` | installed → runs | absent → **silent skip** |
| apex image | `services/api/tests/test_environment_images.py:112` | `resolve_image(...)` errors | `apex-agents-env:0.2.0` present (20.8 GB) → runs | absent → **silent skip** |
| Harbor checkout | `services/api/tests/test_bundles.py:303` | `HARBOR_HELLO_WORLD.is_dir()` | present → runs | absent → **silent skip** |

`test_bundles.py:292` hardcodes an absolute developer path:

```python
HARBOR_HELLO_WORLD = Path(
    "/Users/djb/Projects/datasets/harbor/examples/tasks/hello-world"
)
```

That is the test the ticket's whole digest story rests on
(`test_digest_matches_harbors_own`, "the assertion the whole join rests on"), and in CI it
will not run and will not complain. **The first honest thing 019 produces is a CI run that
reports four skips where today there are zero.** Expect the "green" number to drop.

### Lint is red today

```
uv run ruff check .
images/verifier/example/tests/correctness/values.py:3:1: I001 Import block is un-sorted
images/verifier/example/tests/formatting/style.py:3:1:   I001 Import block is un-sorted
packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py:62:7: UP042 WorldSource inherits from both str and Enum
Found 3 errors.

uv run ruff format --check .
4 files would be reformatted, 143 files already formatted
```

019's lint job is red on the first commit. Two of the three are `--fix`-able; UP042 needs a
`StrEnum` change that touches adapter code 019 does not own.

### There is no type checker at all

`mypy`, `pyright`, and `ty` appear in **zero** pyproject files. The ticket says "mypy or
pyright" as if one is configured. Adding one to a 143-file untyped-in-places codebase is not
an "include a type-check job" line item — see Q3.

### Web

```
web/package.json scripts: dev, build, start, lint, lint:fix, type-check, check
```

- No vitest, no playwright, no test files, no `test` script. Ticket is correct.
- `pnpm type-check` → **clean**. `pnpm lint` → **clean**. Both pass today.
- Stack: Next 16.3.1, React 19.2.8, Tailwind 4, TanStack Query 5, zod 4, pnpm 10.32.1.
- `web/pnpm-workspace.yaml` is inside `web/`, not at the repo root. `web` is its own project
  root; there is no root-level JS workspace.

### CI

`.github/` does not exist. Confirmed. No workflows, no actions, no dependabot.

### Build entry point

No `Makefile`, no `mise.toml`/`.mise.toml`, no `justfile`, and `scripts/` is an **empty
directory**. There is nothing to extend — 019 picks the convention from scratch.

### Git — this blocks the whole wave, not just 019

```
git rev-parse HEAD   → fatal: unknown revision
git count-objects -v → count: 0, in-pack: 0
git branch -a        → (empty)
git remote -v        → (empty)
git status --short   → every path untracked, including .notes/
```

**The repository has zero commits, no remote, and an unborn HEAD on `master`.**
`git worktree add` requires a valid HEAD, so *no worktree can be created at all* until
someone makes an initial commit. See `collisions.md` §Wave 0 — this is step zero for the
entire dispersal, and it is 019-adjacent because 019 owns the root build files that should
be in that first commit.

Also: the default branch is **`master`**, not `main`. Every workflow `on: push: branches:`
filter and every "required check on main" instruction in the tickets is currently wrong.

### Postgres

- Local: **PostgreSQL 18.4 (Homebrew), native, on 5432**, accepting connections.
- Test DSN: `postgresql+asyncpg://ge:ge@localhost:5432/ge_test`, overridable via
  `GE_API_TEST_DATABASE_URL` (`services/api/src/ge_api/testing.py:41,47`).
- `postgres:18-alpine` is **already pulled locally** (425 MB), so CI/local parity is free.

### Docker images present locally (all are CI-absent)

`apex-agents-env:0.2.0` 20.8 GB · `apex-agents-env:0.1.0` 21.3 GB ·
`apex-agents-grader:0.2.0` 3.9 GB · `ge-verifier:0.1.0` 1.17 GB · `postgres:18-alpine` ·
`postgres:16` · `ubuntu:24.04` · `alpine` · `minio`.

### Disk

`.ge-data` is **71 GB** and gitignored. `data_dir` defaults to `Path.cwd() / ".ge-data"`
(`packages/ge-core/src/ge_core/config.py:32-39`, deliberately *not* `~/.ge`). Every git
worktree therefore gets its **own** blob store unless `GE_DATA_DIR` is set. See collisions.

---

## 1. Blocking questions

### Q1 — `make`, `mise`, or `just`?

The repo has **none** of them, so this is a free choice, not a migration.

- **(a) `make`** — zero install, present on every macOS dev box and every GitHub runner. The
  ticket's own acceptance block is written as `make test` / `make test:docker`. Downside:
  `make` has no tool-version story, and `.PHONY` boilerplate.
- **(b) `mise`** — matches the old `rl-studio` convention (`mise check`, `mise openapi`), and
  pins tool versions. Downside: this repo has no `.tool-versions`, no runtime it needs pinned
  that `uv` doesn't already pin, and it adds an install step to CI and to every new laptop.
- **(c) `just`** — nicest syntax, but a third-party binary everyone must install for zero
  benefit over (a) here.

**Recommendation: (a) `make`.** A `Makefile` at the repo root with `test`, `test:py`,
`test:web`, `test:e2e`, `test:docker`, `lint`, `fmt`, `check`. It is what the ticket's
acceptance already asserts, it needs no install in CI, and `uv` already owns the only version
pinning that matters (Python + deps). If the answer is instead "match rl-studio so muscle
memory transfers", say so now and I will write `mise.toml` — but **the answer must be made
before dispersal**, because whichever file it is, it is a root file every worktree touches.

### Q2 — Is the fixture corpus checked into git, and where?

The ticket says "one small real task bundle checked into the repo that every suite can use"
and names `write_bundle` in `services/api/src/ge_api/testing.py` as its seed. Those are two
different things:

- `write_bundle` is a **generator** — it writes a synthetic bundle into `tmp_path`. Nothing
  is checked in.
- A checked-in corpus is **bytes on disk**, and those bytes have a digest that tests will
  pin. The moment they are pinned, editing them is a breaking change to 001/002.

Options:
- **(a) Keep `write_bundle` as the single source, check nothing in.** Simplest; keeps
  determinism tests hermetic; loses "one *real* task bundle".
- **(b) Check in one real Harbor bundle** at `tests/fixtures/bundles/hello-world/` (copied
  from `/Users/djb/Projects/datasets/harbor/examples/tasks/hello-world`) and repoint
  `test_digest_matches_harbors_own` at it, killing the hardcoded `/Users/djb/…` path.
- **(c) Both** — `write_bundle` for synthetic variation, one checked-in real bundle for
  conformance.

**Recommendation: (c), with (b) as the load-bearing half.** The hardcoded developer path at
`test_bundles.py:292` is a live defect that makes the repo's most important assertion
un-runnable by anyone else, and 019 is the only ticket positioned to fix it. **But it lands
in `test_bundles.py`, which 001 and 002 both own** — see §4. Needs a decision on who does it.

### Q3 — Which type checker, and at what strictness?

There is no type checker configured anywhere today. "Include a type-check job (ruff, mypy or
pyright, tsc)" is one clause in the ticket and potentially days of work.

- **(a) No Python type checker this wave.** Ship `ruff check` + `ruff format --check` + `tsc`
  only. Honest, small, and `tsc` already passes.
- **(b) `pyright` at `basic`, non-blocking** (report-only job, does not fail the build).
  Gives the signal without the cleanup.
- **(c) `mypy --strict` blocking.** Almost certainly a multi-day cleanup across 143 files and
  will collide with every other worktree.

**Recommendation: (b).** Add `pyright` in `basic` mode as a **non-required** check, and open a
follow-up ticket to make it required once the baseline is clean. `tsc --noEmit` goes in as
**required** immediately, because it already passes.

### Q4 — What is the actual definition of "the web tests" given the web app has no backend?

This is the biggest gap between what the ticket asks for and what exists.

The ticket asks for tests of "API client and generated-type boundary" and "the trajectory
viewer's streaming state". Verified:

- **There is no generated-type boundary.** `web/src/data/client.ts` is 155 lines of
  fixture-resolving stubs behind a 120 ms `setTimeout`. Its own docstring says so: *"Every
  function here is the shape of an eventual `openapi-fetch` call… Today they resolve fixtures
  behind a small delay."* There is no `openapi-fetch`, no generated types, and
  `services/api/scripts/export_openapi.py` exists but nothing in `web/` consumes it.
- **There is no trajectory viewer.** The component is
  `web/src/modules/transcript-viewer/module.tsx` (140 lines).
- **It has no streaming state.** Its only `useState` is `const [open, setOpen]` for payload
  expansion (`:89`). `running` is derived from a static `transcript.status` string on fixture
  data. There is nothing streaming to test.
- **There is no "start a run" action.** `client.ts` exports read functions plus five editing
  mutations (`setTaskInstruction`, `setCriterionWeight`, …). No `startRun`, no `submitJob`,
  no `grade`. The playwright scenario the ticket specifies — "open a task, **start a run**,
  see the trajectory render, see the grade" — cannot be written, because step two does not
  exist in the product.

Options:
- **(a) Scope web testing to what exists.** vitest over the pure, genuinely testable units:
  `src/contracts` type guards, `src/lib/utils.ts` (`cn`, `formatDuration`, `formatUsd`),
  `src/modules/registry.ts` + `layout.ts` (module resolution and layout math),
  `src/lib/identity-store.ts`, and `client.ts`'s fixture-store mutation semantics. Plus one
  playwright smoke test: load `/tasks`, open a task, assert the workbench renders its modules
  and the transcript viewer shows fixture steps and the grade panel shows a score. Rewrite
  the acceptance block to match.
- **(b) Build the missing product surface first** so the specified E2E is writable. That is
  not 019; it is a new ticket and probably P1.
- **(c) Write the E2E against a mocked "start run" that does not exist in the app.** A test
  that asserts a lie.

**Recommendation: (a), and amend the ticket.** State plainly in the ticket that the E2E is a
**fixture-path smoke test** covering open-task → workbench → transcript → grade, and that
"start a run" is deferred to the ticket that builds the run action. Reject (c).

### Q5 — How are Docker/Harbor/corpus-dependent tests marked, and how is the skip made loud?

Three *different* external dependencies are being conflated into "Docker":

1. **A docker daemon** (`test_environment_images.py`) — cheap, and GitHub runners have it.
2. **A specific 20.8 GB image** (`apex-agents-env:0.2.0`) — not possible in CI.
3. **A local checkout / corpus at `/Users/djb/Projects/datasets/…`** — not in CI, not in git,
   and 001/003/004/005/006/013/015/016 all reference it by absolute path.
4. **Harbor on PATH** (011 wants `@pytest.mark.harbor`).

Proposal, needs sign-off because it is a root-`pyproject.toml` change every worktree inherits:

```toml
[tool.pytest.ini_options]
markers = [
  "docker: needs a docker daemon",
  "bigimage: needs a multi-GB image built locally (apex-agents-env, apex-agents-grader)",
  "corpus: needs the external dataset checkout under /Users/djb/Projects/datasets",
  "harbor: needs the harbor CLI on PATH at the pinned version",
]
addopts = "--strict-markers"
```

- CI runs `-m "not bigimage and not corpus and not harbor"` — it **does** run the plain
  `docker` tests, because runners have a daemon.
- `make test` locally runs everything (deselect nothing).
- `make test:docker` runs `-m "bigimage or harbor or corpus"`.

**Making the skip loud** — three mechanisms, recommend all three:
1. `--strict-markers` so a typo'd marker is an error, not a silent no-op.
2. A `conftest.py` hook at the repo root that writes the deselected/skipped set to
   `$GITHUB_STEP_SUMMARY`, so the PR page shows *"12 tests not run in CI: 6 bigimage,
   4 corpus, 2 harbor"* as a visible block, not buried in log lines.
3. **A guard test that fails when the marked set shrinks.** Pin the expected count of
   `bigimage`/`corpus`/`harbor`-marked tests in one assertion. If someone deletes a Docker
   test or drops its marker, CI goes red instead of quietly getting greener. This is the
   thing that actually stops "015 stays broken for a week"; a summary line does not, because
   nobody reads a summary that says the same thing every day.

**Open question for the team:** does mechanism 3 sound like over-engineering? It is one test
and one number, and it is the only one of the three that has teeth. I recommend it.

### Q6 — Which Postgres, and is the version-specific claim in `testing.py` accurate?

I checked every feature named in the `testing.py:12-16` docstring against the actual schema:

| feature named | where used | Postgres floor |
|---|---|---|
| native enums | `pg_enum` throughout `db/tables/*` | 8.3 |
| generated columns | `tasks.py:241` — `sa.Computed(..., persisted=True)` = **STORED** | 12 |
| partial indexes | `db/tables/*` | ancient |
| `NULLS NOT DISTINCT` | `grading.py:161`, `initial_schema.py:716` | **15** |
| append-only trigger | `initial_schema.py` | any |
| `FOR UPDATE SKIP LOCKED` | `ge_worker/store.py:104,140` | 9.5 |
| `gen_random_uuid()` | 10+ tables, `server_default` | 13 (built-in, no pgcrypto) |

Also checked and **not** found: `uuidv7()`, virtual generated columns, `RETURNING OLD/NEW`,
`MERGE`, temporal constraints, or any `CREATE EXTENSION`. **Nothing in this schema requires
Postgres 18.** The true floor is **15**.

That is good news and it changes the risk story: CI on `postgres:18` is *parity with the dev
box*, not a *requirement*. Recommendation: pin the CI service container to
**`postgres:18-alpine`** anyway — it is already pulled locally, it matches 18.4 native, and
"CI and local run the same major" removes a whole class of future argument. But record in the
workflow a comment that the floor is 15, so a future downgrade is a decision rather than an
outage.

CI service container must provide role `ge` / password `ge` / database `ge_test` — note that
`migrated_database` runs `alembic upgrade head` but **does not create the database**, so
`POSTGRES_DB: ge_test` is mandatory, not optional. Several tickets (003, 006, 013, 014, 015)
also assert against a database named `ge` via raw `psql`; CI does not need it, local does.

### Q7 — Does 019 own the migration round-trip test's CI placement, given nine tickets are about to add migrations?

`test_migrations.py` (`test_schema_matches_models`, the downgrade/upgrade round-trip) is
currently green and emits one warning:

```
UserWarning: Computed default on validity_gate_results.passed cannot be modified
```

That warning is directly on the column **009 is about to change**. Nine tickets in this wave
add migrations (see collisions.md). The round-trip test is the single check that catches two
worktrees creating two alembic heads — but **only after they are merged**, which is too late.

Question: should 019 also ship a **pre-merge multi-head guard** (`alembic heads` returns
exactly one line, asserted in CI)? It is three lines and it is the cheapest possible
insurance for the biggest structural risk in the wave.

**Recommendation: yes, and it should be in 019's first commit, before dispersal.**

### Q8 — What is the required-check set, on which branch, and is there a remote at all?

There is no remote. "A PR with a failing test shows a red required check" is unachievable
until someone creates a GitHub repo and pushes. Needs an answer:

- Which host/org/repo?
- Branch name: keep `master` or rename to `main`? (Everything downstream — workflow triggers,
  branch protection, the tickets' own language — depends on this.)
- Who configures branch protection? An agent cannot; it needs repo admin.

**Recommendation:** rename to `main` in the initial commit (`git branch -m main`) — cheap now,
annoying later — and treat branch protection as a human step 019 documents but does not
perform.

---

## 2. Assumptions I would otherwise make silently

Each of these I would just do. Flagging them because each is wrong under a plausible reading.

1. **I would assume `make` (Q1) and write a root `Makefile`.**
   *Breaks if:* the team wants mise parity with rl-studio. Cost of being wrong: low — one
   file, mechanically translatable — but it is a **root file every worktree touches**, so a
   late switch means a conflict in every open branch.

2. **I would assume the entry point shells out to `uv run pytest` at the repo root, not
   per-package.** `[tool.pytest.ini_options] testpaths` already lists all six directories, so
   one root invocation covers everything.
   *Breaks if:* someone expects per-package isolation (separate venvs per member). Verified
   this is not how the repo works — `[tool.uv] package = false` with a single root venv.

3. **I would assume CI installs with `uv sync` at the root and does not install
   `ge-adapter-apex`'s corpus, poppler, Harbor, or any GB-scale image.** So CI's real number
   is ~527 passed / ~12 not-run, not 539.
   *Breaks if:* someone reads the CI badge as "the same suite that passes locally". It is
   not, and §Q5 mechanism 2 exists to make that visible.

4. **I would assume `web/` tests are configured inside `web/` (its own `vitest.config.ts`,
   `playwright.config.ts`, `pnpm test` script) and the root `Makefile` just shells into it.**
   Not a root JS workspace.
   *Breaks if:* someone later adds a second JS package and expects a root workspace. Cheap to
   change later.

5. **I would assume playwright runs against `next dev` (or `next build && next start`) with
   the fixture data layer, no API, no database.** `client.ts` is fixtures-only, so this is
   the only thing that can work today.
   *Breaks if:* someone expects the E2E to prove the frontend talks to FastAPI. It cannot —
   there is no HTTP call in the frontend at all.

6. **I would assume playwright's browser download is cached in CI and only Chromium is
   installed.** Firefox/WebKit triple the install time for no signal on an internal tool.
   *Breaks if:* cross-browser support is a real requirement. I do not believe it is for a
   contributor-facing internal workbench, but say so if it is.

7. **I would assume the lint job starts red and I fix all three ruff errors plus the four
   unformatted files as part of 019.** Two are `--fix`-able; `UP042` in
   `packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py:62` requires changing
   `class WorldSource(str, Enum)` → `StrEnum`.
   *Breaks if:* that adapter file is owned by another ticket in flight — it is a source file,
   not a test file, and 019 is supposed to be test/CI-only. **This one I would rather ask
   about than assume:** either 019 gets a one-line carve-out to touch `adapter.py`, or the
   `UP042` rule gets a `per-file-ignores` entry and a follow-up ticket. I recommend the
   `per-file-ignores` entry — it keeps 019 out of source files entirely.

8. **I would assume `--strict-markers` and register `docker`/`bigimage`/`corpus`/`harbor` in
   the root `pyproject.toml` now, before 011 and 012 need them**, so those tickets inherit a
   marker vocabulary rather than each inventing one. 011 explicitly plans
   `@pytest.mark.harbor`.
   *Breaks if:* 011 wanted a different name. Cheap, but it is a root file (see §4).

9. **I would assume CI concurrency is `cancel-in-progress: true` per branch** and that the
   Python job, the web job, and the lint job run in parallel as three jobs. The Python suite
   is 17s; total CI wall clock should be dominated by `uv sync` and `pnpm install`, so cache
   both.

10. **I would assume `GE_API_TEST_DATABASE_URL` is how CI points at its service container**
    rather than editing `DEFAULT_TEST_DSN`. The env var already exists
    (`testing.py:47`). Same mechanism is the fix for parallel worktrees (see collisions.md).

11. **I would assume the checked-in fixture bundle is ≤ 100 KB** and contains no world data.
    `write_bundle`'s output is a few hundred bytes; a real `hello-world` is similar.
    *Breaks if:* someone expects a real *apex* task checked in. Those are hundreds of MB with
    hardlinked world files — absolutely not.

12. **I would assume 019 does not add a `docker-compose.yml`.** Ticket 014 says explicitly:
    *"native Postgres 18 on 5432… No docker-compose — do not add one."* CI uses a GitHub
    service container, which is not the same thing and does not violate that rule.

---

## 3. Ticket defects

**D1 — "trajectory viewer's streaming state" describes a component that does not exist.**
The component is `transcript-viewer`, and it has no streaming state (single `useState` for
payload expansion, static fixture `status`). Fix the ticket's wording and its target.

**D2 — "API client and generated-type boundary" describes a boundary that does not exist.**
`web/src/data/client.ts` is fixture stubs; there is no `openapi-fetch`, no generated types,
and nothing in `web/` consumes `services/api/scripts/export_openapi.py`. A test of "the
generated-type boundary" today would test nothing. Either scope it to the fixture-store
semantics that do exist, or make "wire generated types into web" its own ticket.

**D3 — The specified E2E is unwritable.** "open a task, **start a run**, see the trajectory
render, see the grade" — there is no run action anywhere in `web/src/data/client.ts` or
`hooks.ts`. The E2E must be rescoped (Q4) or the ticket must depend on a run-action ticket
that does not exist.

**D4 — "make test … exits 0 on a clean checkout with Postgres running" is false on a clean
checkout.** A clean checkout has no `/Users/djb/Projects/datasets/harbor`, so
`test_digest_matches_harbors_own` skips; and if `make test` includes the lint job, it exits
non-zero today (3 ruff errors). The acceptance needs to say which of `test`/`check` is being
asserted and to acknowledge the skips.

**D5 — The ticket says "24 suites"; there are 25 files / 539 tests.** Minor, but it is the
number people will quote.

**D6 — `depends_on: []` is wrong in spirit.** 019 has no *ticket* dependency, but it has a
hard *repo* dependency: **the repo has no commits.** 019 cannot produce "a PR with a red
required check" without an initial commit, a remote, and branch protection. That should be
written into the ticket as an explicit prerequisite, because right now it reads as
day-one-ready and it is not.

**D7 — "Include a lint and type-check job (ruff, mypy or pyright, tsc)" understates the work.**
No Python type checker exists in any pyproject. See Q3.

**D8 — Ticket says `make test:docker` "runs them" locally, but conflates four distinct
external dependencies** (daemon / multi-GB image / external corpus checkout / harbor CLI).
The corpus dependency in particular is not Docker at all and is referenced by absolute
developer path in at least eight tickets. Needs the four-marker split from Q5.

**D9 — The Postgres-18 framing is wrong.** The `testing.py` docstring's feature list has a
floor of **15**, not 18 (verified feature by feature). The ticket's implication that CI needs
Postgres 18 for correctness is inaccurate; 18 is a *parity* choice. Worth correcting so a
future CI cost decision is made on facts.

**D10 — "A PR touching only `web/` still runs the web suites and the type check" implies path
filtering that then has to be reconciled with required checks.** If jobs are skipped by
`paths:`, a required check never reports and the PR blocks forever. This is a classic
GitHub footgun and the ticket should say explicitly: **no `paths:` filters on required jobs**;
run everything (the Python suite is 17 seconds).

**D11 — No branch is named.** Repo default is `master`, tickets talk about `main`.

---

## 4. File ownership — 019 is a collision hotspot

019 is the only ticket in the wave whose files are *root* files. Full detail in
`collisions.md`; the 019-specific view:

### Files 019 creates (uncontested)

| path | note |
|---|---|
| `Makefile` | new, root — but see below |
| `.github/workflows/ci.yml` | new |
| `.github/workflows/` (any others) | new |
| `conftest.py` (repo root) | new — CI summary hook + multi-head guard |
| `tests/fixtures/bundles/hello-world/**` | new, if Q2 answered (b)/(c) |
| `web/vitest.config.ts` | new |
| `web/playwright.config.ts` | new |
| `web/src/**/*.test.ts(x)` | new |
| `web/e2e/**` | new |
| `web/.gitignore` | append (playwright-report, test-results) |

### Files 019 must modify — every one of these is contested

| path | who else touches it | severity |
|---|---|---|
| **`pyproject.toml` (root)** | **002** (harbor pin/extra), **011** (`harbor` marker), and any ticket adding a dependency | **HIGH** — single file, single `[dependency-groups] dev` list, single `[tool.pytest.ini_options]` block. Guaranteed conflict. |
| **`uv.lock`** | every ticket that adds a dependency (002, 019, likely 016, 018) | **HIGH** — 642 KB generated file. Git will conflict and the conflict is unresolvable by hand; it must be regenerated. |
| **`services/api/src/ge_api/testing.py`** | **009** (must change `pass_gate` — it writes `ValidityGateResult`, the exact table 009 alters), **007** (needs a visibility fixture), **013** (cost/credential fixture), **005** (bundle storage shape) | **HIGH** — 019 is told to make this "the single source" of fixtures at the same moment four other tickets need to add to it. |
| **`services/api/tests/test_bundles.py`** | **001** (four new named determinism tests), **002** (harbor conformance test) | **HIGH** — and 019's Q2 fix (killing the hardcoded `/Users/djb/…` path) lands in the same file. Three tickets, one file. |
| **`README.md`** | **002** (record the Harbor pin), **003** (document the regenerate-manifest procedure) | MEDIUM |
| **`packages/ge-adapter-apex/src/ge_adapter_apex/adapter.py`** | the UP042 lint fix, if 019 takes it | MEDIUM — see assumption 7; recommend 019 does **not** touch it |
| **`images/verifier/example/tests/*.py`** | the two I001 lint fixes; **016** owns `images/verifier/` | LOW-MEDIUM |
| **`web/package.json`** | nobody else this wave | LOW |
| **`.gitignore` (root)** | possibly others | LOW |

### The structural point

**Every worktree will branch from a `pyproject.toml` and a `uv.lock` that 019 is rewriting.**
If 019 disperses in parallel with anything, the merge order determines who regenerates the
lock file, and `uv.lock` conflicts cannot be resolved by picking hunks. That is the argument
for the Wave-0 split in `collisions.md`: **019's root-file half must land on main before any
other worktree is created.**

### Recommended 019 split

- **019-A (lands on main first, before dispersal, ~1 hour):** initial commit + `Makefile` +
  root `pyproject.toml` marker/addopts changes + root `conftest.py` (summary hook + alembic
  multi-head guard) + `.github/workflows/ci.yml` + ruff `per-file-ignores` for UP042. Touches
  only root files and no test bodies. Everyone branches after this.
- **019-B (own worktree, fully parallel, touches only `web/`):** vitest + playwright +
  web tests. Zero overlap with any Python ticket.
- **019-C (must be serialized against 001/002, or folded into 001):** the shared fixture
  corpus and the `test_bundles.py` hardcoded-path fix.

I recommend folding **019-C into 001**, since 001 is already the ticket rewriting
`test_bundles.py` and its whole subject is the digest fixtures.
