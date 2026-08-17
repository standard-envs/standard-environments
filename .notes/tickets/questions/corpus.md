# Question harvest — corpus / storage / ingest cluster

Tickets 001, 002, 003, 004, 005, 006, 013.

Everything below was checked against the code and the filesystem, not against the ticket
prose. Where a ticket's claim held up I say so; where it did not I give the command and the
number.

## Measurements taken (shared across tickets)

| Fact | Value | How |
|---|---|---|
| Corpus task dirs | 480 (+ `README.md`, `dataset.toml` = 482 entries) | `ls tasks \| wc -l` |
| Manifest entries | 480 | `read_dataset_manifest` |
| Manifest drift | 0 of 8 random entries match | recomputed `harbor_content_digest` |
| Hashed files, whole corpus | 84,456 | `collect_hashed_files` over all 480 |
| Logical bytes tar would write | **168.1 GB** | sum of `st_size` over all hashed files |
| Unique inodes | 10,694 / **11.9 GB** | dedup by `(st_ino, st_dev)` |
| First 100 manifest entries: inode-unique | **5.86 GB** | same, first 100 |
| First 100 manifest entries: content-unique | **5.31 GB** | dedup by sha256 |
| `.ge-data/blobs` | 71 GB, 306 blob files | `du -sh` |
| Hash cost | ~0.05 s/task warm → **~25 s for 480** | timed 5 tasks |
| `tasks` rows | 294 (244 names; 244 at v1, 50 at v2), all `state=draft` | psql |
| `trials` / `trial_rewards` / `jobs` | 8 / 16 / 1 | psql |
| `trials` joining `tasks` on digest | **3 of 8** | psql |
| `environment_images` / `task_environment_images` | 2 (both resolved, `local_image_id`) / 50 (all `role=agent`) | psql |
| `cost_attribution.credential_source` | **does not exist** | `\d cost_attribution` |
| Harbor CLI | 0.21.0 on PATH; **`import harbor` fails — not installed** | `harbor --version`, `uv run python -c "import harbor"` |
| Free disk | 2.6 TB | `df -h` |

Two facts that reframe several tickets:

1. **`harbor sync` already exists** and does exactly what 003 wants — `src/harbor/cli/sync.py`,
   `sync_dataset()`, registered at `src/harbor/cli/main.py:177` as `harbor sync`. It recomputes
   every task and file digest via `Packager` and writes `dataset.toml` back.
2. **Hashing the corpus is cheap** (~25 s warm for all 480), not "minutes of IO". The expensive
   part of ingest is `put_dir`, not `harbor_content_digest`.

---

## 001 — Packer determinism harness

**Verified true:** `harbor_content_digest("…/tasks/cw134-aditi-01")` returns
`sha256:0bee8533c1334bbbc2a1598ee1f49f8be72a7811d1ec5624c1e12e4270b46b91`, stable across
repeated calls, 118 hashed files. All line citations are exact (`bundles.py:105`, `:155`,
`:127-133`; `local_storage.py:151`, `:41`).

### Blocking questions

**1a. The hardlink test as written is false for one of the two digests. Which one is the
ticket asserting?**

I ran it. Two trees, identical content, one with `y.bin` as a copy and one with `y.bin` as a
hardlink to `x.bin`:

```
archive bytes equal: False   (190 vs 195 bytes)
harbor digest equal: True
```

`TarFile.gettarinfo` rewrites the second occurrence of an inode as `LNKTYPE`, so
`archive_dir` output — and therefore `tasks.archive_digest` — **is not hardlink-invariant**.
The scope bullet says "a hardlinked duplicate file inside one bundle does not change the
digest", which is true of the Harbor digest and false of the archive digest.

Worse, scope bullet 2 asserts *both*: "copies a tree to a second path … then asserts the
Harbor digest **and the `archive_dir` bytes** are identical". If the copy step does not
preserve hardlinks (`cp -r` does not; `cp -al` and `rsync -H` do), that test fails on any
tree containing an intra-bundle hardlink.

- **Option A (recommended):** split the assertion. `test_harbor_digest_ignores_hardlink_aliasing`
  asserts only the Harbor digest, and a second test
  `test_archive_bytes_are_not_hardlink_invariant` pins the *opposite* for `archive_dir`, so the
  asymmetry is documented rather than latent — the same treatment the ticket already gives the
  `.gitignore` case.
- **Option B:** make `_pack_dir_into` hardlink-blind by passing `dereference=True` to
  `tarfile.open`, so archive bytes become a pure function of content. This changes every
  existing `archive_digest` in the database and in `.ge-data/blobs`, which the README's
  "reasonable findings" rule explicitly puts out of scope for a single ticket.

I recommend A. B is a real improvement and belongs in 005, which is already rewriting how
bundles are stored.

**1b. The apex corpus does not exercise the branch the ticket says it does.** I checked: the
hardlinks are **cross-task**, not intra-task —
`tasks/cw134-aditi-01/environment/filesystem/1. TAM/TAM_Sensitivity_Scenarios.xlsx` has
`nlink=16`, and all 16 paths are in *sibling task directories*. Within any one task tree each
inode appears once, so no `LNKTYPE` entry is ever emitted for an apex bundle. The ticket's
justification ("the apex corpus hardlinks shared world files … so this is a real branch") is
right about the tarfile branch and wrong about why. Keep the test — it guards a real
behaviour — but the rationale should say "so that per-file CAS in 005 cannot silently change
export bytes", which is the actual consumer.

### Assumptions I would otherwise make silently

- **I would assume the mtime/mode/path test is allowed to construct its second tree with
  `shutil.copytree`.** If the intent was `cp -al`-style hardlink preservation, the test proves
  something different. Breaks: the test passes for the wrong reason and 1a's trap stays live.
- **I would assume `umask 077 vs 022` means setting file modes explicitly on the copy, not
  actually calling `os.umask` in the test process.** Calling `os.umask` is process-global and
  leaks into every test that runs after it in the same worker. Breaks: intermittent unrelated
  failures.
- **I would assume "different directory-creation order" is unobservable and the test is a
  formality.** `_pack_dir_into` sorts `rglob("*")` by posix path, and `collect_hashed_files`
  sorts by relpath, so creation order cannot reach either digest. I would write it as a
  regression guard and say so in the docstring.
- **I would assume the corpus digest assertion is pinned to `cw134-aditi-01` as a literal and
  is expected to break the next time the harness is edited.** It is a fixture of *today's*
  bytes, not an invariant. Breaks: someone edits `tests/.lib/` corpus-wide again and reads the
  failure as a packer regression — the exact investigation 001 exists to prevent. I would put
  that warning in the test's docstring.
- **I would assume the corpus digest test must be skipped when
  `/Users/djb/Projects/datasets` is absent**, since that path is outside the repo and CI (019)
  will not have it. Breaks: 019 goes red on every machine that is not this laptop.
- **I would assume `__pycache__/x.pyc` in the `.gitignore` test must be created under a
  *hashed* directory** (`environment/`, `tests/`, `solution/`, `steps/`). A `.pyc` at the
  bundle root is never collected regardless of ignore rules, so the test would pass vacuously.

### Ticket defects

- Scope bullet 3 and Acceptance name `test_harbor_digest_ignores_hardlink_aliasing`, whose
  statement is only true for the Harbor digest. See 1a.
- Scope bullet 2's "and the `archive_dir` bytes are identical" is unsatisfiable in general.
  See 1a.
- The Notes say "No apex task has one today (verified)" about `.gitignore`. I re-verified:
  correct, no `.gitignore` in any of the 480 trees.

### File ownership

- `services/api/tests/test_bundles.py` — **shared with 002** (conformance test lands here too)
- `packages/ge-core/tests/test_local_storage.py` — **shared with 005**
- No source files. No migration.

---

## 002 — Pin Harbor 0.21.0 and assert digest conformance

### Blocking questions

**2a. `import harbor` fails today. Does this ticket install Harbor into the workspace, and
from where?** `uv run python -c "import harbor"` → `ModuleNotFoundError`. The CLI at
`~/.local/bin/harbor` is a separate tool install. `packages/ge-core/pyproject.toml:18` declares
`harbor = ["harbor>=0.21.0,<0.22"]` as an optional extra that is not synced. The acceptance
block requires `uv run python -c "import harbor; print(harbor.__version__)"` to print the
pinned version — that cannot pass without an install step the ticket does not scope.

- **Option A (recommended):** add a `harbor` dev-dependency-group entry sourced from the local
  checkout (`{ path = "/Users/djb/Projects/datasets/harbor", editable = true }`) and have CI
  install it. Downside: an absolute path in `pyproject.toml`, which breaks on any other machine.
- **Option B:** install from PyPI if `harbor` is published there. I did not verify it is —
  the only Harbor I can see is the local source tree at `/Users/djb/Projects/datasets/harbor`
  (version 0.21.0 in its `pyproject.toml`). Someone needs to confirm publication before this
  is chosen.
- **Option C:** keep the conformance test skip-only and drop the `import harbor` clause from
  acceptance, treating "runs when a developer has Harbor" as sufficient for this wave.

I recommend B if Harbor is on PyPI, C if not. A makes the repo un-clonable.

**2b. The "exactly one place" grep is already false and the ticket's own scope makes it
falser.** Right now:

```
README.md:6                         Harbor v0.21.0 owns …
cli/example/demo-sheet/README.md:7  Verified with harbor 0.21.0 …
packages/ge-core/pyproject.toml:18  harbor = ["harbor>=0.21.0,<0.22"]
```

Three hits before the ticket starts, and the scope explicitly adds a fourth ("record it in
`README.md`"). The acceptance says the grep must return "the pin plus the test that reads it,
and nothing else". Options: narrow the grep to `--include=pyproject.toml --include=*.py`
(still two hits: the pin and the test), or restate the criterion as "exactly one
machine-readable pin; prose mentions may reference it". I recommend the latter and I would
delete the `cli/example/demo-sheet/README.md` mention or make it read "the pinned Harbor".

**2c. Is `harbor>=0.21.0,<0.22` a pin?** It is a range. A `0.21.4` release would satisfy it and
the drift assertion would then fail against `0.21.0`. Pin exactly (`harbor==0.21.0`), or keep
the range and assert only the minor. I recommend exact — the ticket title says "Pin".

### Assumptions I would otherwise make silently

- **I would assume the pin lives in `packages/ge-core/pyproject.toml` (where the extra already
  is) and the test reads it via `importlib.metadata.version("harbor")` rather than parsing
  TOML.** Breaks: if the pin is expected in the root `pyproject.toml`, the grep criterion
  points at the wrong file.
- **I would assume the three fixture trees are built in `tmp_path`, not taken from the corpus**,
  so the test runs without `/Users/djb/Projects/datasets`.
- **I would assume "empty-ish task" means `task.toml` + `instruction.md` only.** A genuinely
  empty directory produces `sha256` of the empty string from both implementations, which is a
  conformance test that cannot fail.
- **I would assume the conformance test calls
  `harbor.publisher.packager.Packager.compute_content_hash(dir)` and compares the `sha256:`-
  prefixed form.** I read their code: `Packager.compute_content_hash` returns
  `(hash, files)` — a tuple — and `compute_file_hash` returns **bare hex**, no `sha256:`
  prefix. Our `harbor_content_digest` returns `sha256:<hex>`. Comparing without normalising
  gives a test that always fails. Breaks: an hour lost to a formatting mismatch that looks
  like a real divergence.
- **I would assume "skipped with a clear reason" means `pytest.importorskip("harbor")` with a
  reason string**, and that a `SKIPPED` is acceptable in CI. If 019 wants Harbor present in CI
  so this never skips, that is a 019 requirement nobody has stated.

### Ticket defects

- Acceptance's `import harbor` clause cannot pass today (2a).
- Acceptance's grep criterion contradicts the ticket's own scope (2b).
- "the pinned Harbor version" is described as if singular; the existing declaration is a range
  (2c).
- Minor: the Notes give the Harbor source path as `/Users/djb/Projects/datasets/harbor`,
  `harbor/publisher/packager.py`. Actual path is `src/harbor/publisher/packager.py`.

### File ownership

- `packages/ge-core/pyproject.toml` (the pin)
- `README.md` — **shared with 003**
- `services/api/tests/test_bundles.py` — **shared with 001**
- `uv.lock` (regenerated if Harbor is installed) — **shared with anything that touches deps**
- `cli/example/demo-sheet/README.md` (if the stray `0.21.0` is cleaned up)
- Possibly a new `packages/ge-core/src/ge_core/harbor_pin.py`. No migration.

---

## 003 — Reconcile the drifted corpus

**Verified true:** 0 of 8 randomly sampled manifest entries match recomputed digests. 294 rows
/ 244 names / 50 at v2. All line citations exact (`ingest.py:368`, `:892`, `:206`).

### Blocking questions

**3a. Use `harbor sync` rather than writing a refresher — but it edits a file in a different
repo. Who owns that edit?** The ticket says "Prefer Harbor's own manifest writer; if it is not
exposed, write the refresher in `ingest.py`". It **is** exposed: `harbor sync`
(`src/harbor/cli/sync.py::sync_dataset`, wired at `src/harbor/cli/main.py:177`). It recomputes
every task and file digest with `Packager` and writes `dataset.toml` back, returning a
`DigestChange` list. So the fallback branch should not be taken, and writing a second manifest
writer in `ingest.py` would create exactly the "two answers to one question" this codebase
keeps designing against.

The consequence nobody has named: the file it rewrites is
`/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/dataset.toml` — **outside
`general-environments`**, in a repo this ticket's worktree does not contain.

- **Option A (recommended):** 003 runs `harbor sync` as an operator step, documents it as *the*
  procedure, and ships only the read-only `--verify` auditor plus the docs. No manifest-writing
  code in this repo at all.
- **Option B:** wrap `harbor sync` behind `ge-ingest dataset --refresh-manifest`, which means
  taking a hard `harbor` dependency on the CLI path (see 2a) and shipping a command that
  mutates another repo's working tree.

I recommend A. It is also the smaller diff and keeps 003 at its stated size.

**3b. There is no `stale` state. What does "mark the 194 v1-only rows as stale" mean
concretely?** `review_state` is `draft | validated | submitted | in_review |
changes_requested | accepted | rejected` — no `stale`. All 294 rows are currently `draft`.

- **Option A (recommended):** use the existing `superseded_by_task_id` mechanism. It is already
  what `ingest_bundle` sets when a new version lands (`bundles.py:422-431`), it is semantically
  exactly "this row is no longer current", and it needs no schema change. The 194 v1-only rows
  get superseded automatically when 006 ingests their v2, with **no explicit marking step at
  all**.
- **Option B:** add a `stale` value to the `review_state` enum. That is a migration, an enum
  value with no reviewer meaning, and the README's own rule says a finding needing an unplanned
  schema change becomes a follow-up.
- **Option C:** delete the 244 v1 rows and re-ingest clean. Simplest final state; destroys the
  only evidence of what the corpus looked like before the harness edit, and orphans 5 of the 8
  existing trials that already fail to join (see 013).

I recommend A, and I would delete the "mark as stale" bullet in favour of "verify that 006
supersedes them".

**3c. Refreshing the manifest makes the existing 294 rows unreachable by name. Is the intended
end state 480 rows or 724?** After `harbor sync`, the manifest carries current digests. 50 of
them already have rows (the v2 ones). The other 430 do not. A full 006 ingest therefore
produces **294 + 430 = 724 rows for 480 names** — 244 names carrying a stale v1 plus a current
v2, and 236 names at v1. The acceptance block asks for "a row count matching the documented
decision", which means this number must be decided *here*, before 006 runs, because after 006
it is expensive to undo. My recommendation: 724, superseded per 3b, and say so explicitly in
the PR so 006's `select count(*) from tasks` is not read as a bug.

### Assumptions I would otherwise make silently

- **I would assume `--verify` is a flag on the existing `dataset` subcommand, not a new
  subcommand**, and that it short-circuits before `_ingest_build_context` and before any
  `ImageCache`, so it needs no database and no docker. Breaks: `--verify` shells out to docker
  on a machine that has none, or opens a session it does not need.
- **I would assume `--verify` prints exactly the string in the acceptance block**
  (`480 entries, 480 matching, 0 drifted, 0 missing`) as its final line, since the acceptance
  greps for it.
- **I would assume "first three drifted names with both digests" is printed in manifest order,
  not in discovery order** (identical here, since the walk is manifest-ordered).
- **I would assume `--verify` recomputes all 480, not a sample.** That is ~25 s warm, ~a few
  minutes cold — acceptable, and it is the whole point of the mode. Note this is the *exact*
  computation 004 exists to avoid on the import path; the two are not in conflict but a reader
  will think they are, so I would say so in the docstring.
- **I would assume the procedure doc goes in `README.md`, not a new `notes/` directory** (the
  ticket offers both; the repo has no `notes/`, and `.notes/` is the ticket store).
- **I would assume nothing deletes rows.** The ticket says "repair the 294 rows" in its title
  and "keep them" in its scope; those read differently and I would take the scope.

### Ticket defects

- The title says "repair the 294 rows"; the scope recommends keeping them and superseding.
  Pick one wording — the title currently promises a mutation the scope declines to make.
- "if it is not exposed, write the refresher in `ingest.py`" — it is exposed (3a). The
  conditional should collapse.
- "mark the 194 v1-only rows as stale" names a state that does not exist (3b).
- The acceptance runs `--verify` *before* and *after* the refresh and expects
  `480 entries, 0 matching, 480 drifted` first. That before-shot must be captured **before**
  `harbor sync` runs, and `harbor sync` is not reversible without a git checkout of the
  datasets repo. Worth an explicit "commit/stash `dataset.toml` first" line.
- Spec-gap note 1 in the tickets README ("No manifest-regeneration step is specified anywhere")
  is true of the SPEC but not of the tooling — Harbor ships the step. The gap is that we never
  ran it, which is a smaller and more fixable finding.

### File ownership

- `services/api/src/ge_api/services/ingest.py` — **heavy collision with 004 and 005**
- `services/api/src/ge_api/cli.py` — **collision with 004**
- `services/api/tests/test_corpus_ingest.py` — **collision with 004, 013**
- `README.md` — **collision with 002**
- **Outside the repo:** `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/dataset.toml`
- Shared mutable state: the `ge` database and `.ge-data/blobs`. No migration.

---

## 004 — Trust the manifest, spot-check a sample

### Blocking questions

**4a. The acceptance criterion is already met by doing nothing. What is the real target?**
I timed it: `harbor_content_digest` averages **0.05 s/task warm** — roughly **25 seconds for
all 480**, against an acceptance bar of "under 60 seconds". A `--dry-run` today would very
likely already pass. The ticket's premise ("today's full-hash dry run over 480 tasks is minutes
of IO") is a cold-cache number, and it is not what the acceptance measures.

The real cost this ticket removes is not hashing, it is the **168.1 GB of logical reads** that
hashing performs — which matters on a cold cache, on a network filesystem, and on a machine
whose page cache is not already warm from three prior runs.

- **Option A (recommended):** change the acceptance to a measured-work criterion rather than a
  wall-clock one: `digests: sample-checked 24/480 (manifest trusted)` **plus** an assertion
  that fewer than 30 `harbor_content_digest` calls were made (countable in a test with a spy).
  Wall clock on a warm laptop proves nothing.
- **Option B:** keep the 60 s bar but require it measured cold (`sudo purge` on macOS first).
  Reproducible-ish, but hostile in CI.

I recommend A. B leaves a criterion that can pass by accident.

**4b. `ingest_bundle` hashes the tree a second time. Does 004 own that change?** The corpus
path calls `harbor_content_digest` at `ingest.py:566`, and then `ingest_bundle` calls it again
at `bundles.py:369` for every task it actually inserts. Trusting the manifest at `:566` while
leaving `bundles.py:369` alone removes only half the work — every newly-ingested task still
gets fully hashed. Fixing it means adding a `digest: str | None = None` parameter to
`ingest_bundle`, which is in **005's file** and on the authored-submit path 004's scope says
it is not touching.

- **Option A (recommended):** 004 adds the optional parameter (a pure addition, default
  preserves today's behaviour) and coordinates the merge with 005. The change is ~4 lines.
- **Option B:** leave it, and accept that the first full ingest still hashes 168 GB once. That
  makes 004 a resumption optimisation only, which is still worth having but is not what the
  ticket claims.

**4c. Same file, same function: `ingest_bundle` calls `storage.put_dir` at `bundles.py:372`
*before* the already-indexed check at `:374`.** So an already-stored bundle is re-packed and
re-hashed on every re-submit. The corpus path guards this at `ingest.py:585`, so it does not
bite ingest — but it is the same "expensive step before the cheap check" defect 004 is written
to fix, one layer down. Is it in scope? I recommend yes, as a two-line reorder, because 004 is
the only ticket in the wave that will ever look at this code path. Flag it, do not silently
fix it.

### Assumptions I would otherwise make silently

- **I would assume the sample seed is derived from the manifest content hash**
  (`dataset_content_hash(entries)`), not from a hardcoded literal or the wall clock. That gives
  "a re-run checks the same tasks" *and* "a changed corpus checks a different sample", which is
  the property you actually want. A fixed literal seed means the same 24 tasks are checked
  forever and the other 456 are never verified by anyone.
- **I would assume `max(10, 5% of entries)` yields 24 for 480** (5% = 24). The acceptance's
  `24/480` confirms it, so `ceil` vs `floor` does not bite here — but it does at 199 entries.
  I would use `max(10, ceil(0.05 * n))`.
- **I would assume the sample is drawn from the *selected* entries when `--limit` is passed,
  not from all 480.** Otherwise `--limit 5` spot-checks 24 tasks it is not ingesting.
- **I would assume a sampled mismatch raises `DigestMismatchError` immediately, before any
  commit**, matching `_abort_on_systematic_mismatch`'s existing "leave the index short, not
  wrong" contract.
- **I would assume `--verify-all` and `--allow-digest-drift` together mean "recompute
  everything and index under the computed value anyway"**, and that `--verify-all` +
  sampling flags are mutually exclusive rather than silently overriding.
- **I would assume the `already_indexed` skip at `ingest.py:585` now keys on the *manifest*
  digest.** That is the whole resumability win. It also means: if the manifest is stale, a run
  skips a task whose bytes have changed — which is precisely the failure 003 exists to prevent,
  and is why 004 depends on 003 rather than the reverse. I would put that sentence in the
  docstring.
- **I would assume the dry-run report keeps reporting `already_indexed` (not `verified`) for
  the 294 rows already present**, because `_ingest_one_task` checks the database *before* the
  `dry_run` branch (`:585` precedes `:597`). Anyone expecting `would ingest 480` from a dry run
  will be surprised.

### Ticket defects

- The 60-second acceptance bar is already satisfied (4a).
- "today's full-hash dry run over 480 tasks is minutes of IO" — unverified as stated; warm it
  is ~25 s. The 168 GB figure is the honest one and is now measured.
- The scope does not mention `ingest_bundle`'s second hash, without which the saving is partial
  (4b).
- The acceptance names `services/api/tests/test_corpus_ingest.py -k sample`. That file exists
  and has 6 tests; none currently match `sample`, so `-k sample` returns "no tests ran"
  (exit 5) until the new one lands. Fine, but the PR should show the exit code.

### File ownership

- `services/api/src/ge_api/services/ingest.py` — **heavy collision with 003 and 005**
- `services/api/src/ge_api/services/bundles.py` — **collision with 005** (the `digest`
  parameter, and possibly the put/check reorder)
- `services/api/src/ge_api/cli.py` — **collision with 003**
- `services/api/tests/test_corpus_ingest.py` — **collision with 003, 013**
- No migration.

---

## 005 — Store bundles by reference *(largest item — most scrutiny)*

**Verified:** `.ge-data/blobs` is 71 GB over 306 blob files for 294 tasks. The corpus is
168.1 GB logical across 84,456 hashed files, deduplicating to **11.9 GB over 10,694 unique
inodes** — a 14.1× ratio. So the ticket's diagnosis is exactly right and, if anything,
understated: a full 480-task ingest under today's packer lands near **116 GB**.

### Blocking questions

**5a. The acceptance threshold is below the theoretical floor of the recommended option. Which
gives — the number or the design?** This is the single highest-stakes question in the cluster.

Acceptance: "The delta for 100 apex tasks must be **under 5 GB**." I measured what the first
100 manifest entries actually contain:

```
first 100 manifest entries: logical 26.0 GB
                            inode-unique   5.86 GB (4,491 inodes)
                            content-unique 5.31 GB (3,778 distinct sha256)
```

A **perfect** per-file CAS — option 1, storing every distinct byte exactly once, with zero
overhead — lands at **5.31 GB**. The bar is 5 GB. Option 1 cannot pass as written. (Per-file
gzip would close the 6% gap on paper, but most of the volume is `.docx`/`.xlsx`, which are
already deflate containers, so the real saving is small and it costs the ability to hardlink
into the store.)

Option 2 — external reference, store nothing — trivially passes with a delta near 0 GB. So the
acceptance number silently mandates option 2 while the scope prose recommends option 1 ("This
is the shape that actually deduplicates the shared world files").

- **Option A (recommended):** keep per-file CAS and set the bar at **≤ 6.5 GB for the first
  100** (5.31 GB content + inode/manifest overhead + margin), and add the number that actually
  matters: **≤ 15 GB for all 480** (11.9 GB unique + overhead), against 116 GB today. That is
  a 90% reduction and it is the claim worth making.
- **Option B:** choose external reference, accept a ~0 GB delta, and take the portability cost
  in 5b below.
- **Option C:** per-file CAS *plus* per-file gzip. Meets 5 GB only marginally, complicates
  materialisation, and buys little on this corpus.

I recommend A. The "under 5 GB" figure appears to have been derived from "245 MB/task today,
target something much smaller" rather than from the corpus, and it is off by just enough to
force the wrong design.

**5b. What breaks if bundle bytes are not in the blob store — and it breaks silently.** I
traced every consumer of `tasks.archive_digest`:

| Consumer | Behaviour if `archive_digest` is NULL |
|---|---|
| `routers/tasks.py:160` — `detail.bundle_url = storage.url_for(...) if task.archive_digest else None` | **`bundle_url` becomes `null` for all 480 benchmark tasks.** No error. The API just stops offering a download. |
| `routers/bundles.py:117` — `if task.archive_digest and not await storage.exists(...)` | The integrity check **short-circuits to pass**. A task with no bytes anywhere reports healthy. |
| `packages/ge-core/adapters/local_runner.py` | Does not read storage at all — it runs `harbor run` against a `job.yaml` pointing at an on-disk path. So running a task is unaffected *today*. |
| Worker (`services/worker/src/`) | No `storage.` calls at all. |

So under option 2 the concrete losses are:

1. **The download URL disappears from the API for every imported task**, with no error and no
   log line. That is the export/portability break, and its worst property is that it is
   invisible — you find out when a buyer clicks a null link.
2. **The integrity check inverts.** `bundles.py:117` exists to turn "indexed but not stored"
   into a 502 incident. With NULL archive digests it can never fire, so the one alarm covering
   this failure mode is disarmed by the change that makes the failure mode possible.
3. **The platform gains a dependency on a laptop path.** `(harbor_digest, source_path,
   verified_at)` means the bytes live at `/Users/djb/Projects/datasets/...`. Nothing else in
   the system references a path outside object storage. Tickets 014 and 015 run tasks through
   our own queue; a worker on another host cannot resolve that path.
4. **`verified_at` decays.** Stored bytes are immutable by construction. A referenced tree can
   be edited — which is *exactly what happened on 2026-08-17* and is the whole cause of 003.
   Option 2 makes the corpus mutable-under-the-index by design.

Under option 1, none of 1–4 apply: the bytes are in the store, `archive_dir` is reproducible
from the manifest blob, and `archive_digest` stays meaningful and non-null.

**My recommendation: option 1, per-file CAS.** It is more work, and it is the only one of the
two that keeps the system's existing invariants true.

**5c. Byte-identical materialisation and hardlinks.** The acceptance requires
`test_referenced_bundle_round_trips_to_identical_archive`: materialise from the store, and
assert `archive_dir(materialised) == archive_dir(original)`. Per 001's finding, `archive_dir`
output **depends on intra-bundle hardlink structure** (I measured 190 vs 195 bytes on a
two-file tree). A per-file CAS materialiser that writes each file independently produces no
hardlinks, so for any tree containing an intra-bundle hardlink the round-trip is **not** byte
identical.

The apex corpus is safe — its hardlinks are cross-task, so no single task tree contains an
intra-bundle alias (verified). But the test will be written against a fixture, and the obvious
fixture to write is one with a hardlink in it.

- **Option A (recommended):** the per-file manifest records `(relpath, file_digest, mode,
  is_dir)` **and** groups relpaths that shared an inode, so materialisation can recreate the
  hardlink. Faithful, and it also gives you back the intra-bundle dedup in the archive.
- **Option B:** make `_pack_dir_into` hardlink-blind (`dereference=True`), so archive bytes
  become a pure function of content and materialisation is trivially exact. **This changes
  every existing `archive_digest`** — 306 blobs and 294 rows — so it is a re-derivation event,
  not a refactor. It is also the cleanest long-run answer.

I recommend B *if* the team is willing to declare the existing blob store re-derivable (the
ticket already says "do that only after the new path is proven"), otherwise A.

**5d. What exactly is stored by reference — bundle-level or file-level?** The ticket's option 1
says "each file once under its own sha256 plus a manifest blob listing `relpath → file
digest`", and adds "it is the same manifest Harbor's digest is already computed over". That
last clause is *nearly* true and the difference matters: Harbor's digest is
`sha256(Σ "relpath\0filehash\n")` over `collect_hashed_files` — **which excludes files outside
`environment/`, `tests/`, `solution/`, `steps/` and the three root files**, and applies
`.gitignore`/`_DEFAULT_IGNORES` filtering. `archive_dir`, by contrast, packs **`rglob("*")` —
everything**, ignore rules and all.

So a manifest built from `collect_hashed_files` is **not** sufficient to reproduce
`archive_dir` output. Any file the packer includes and the hasher skips (a stray
`__pycache__/`, a `.DS_Store`, a `notes.txt` at the bundle root) would be lost on
materialisation, and the round-trip test in 5c would fail — or worse, pass on a clean fixture
and fail on a real bundle.

- **Option A (recommended):** the CAS manifest is built from `rglob("*")` (the packer's file
  set), not from `collect_hashed_files`. It is a *different* manifest from Harbor's and must be
  documented as such, alongside the two digests the module docstring already distinguishes.
  This repo now has three manifests-of-a-tree; that needs saying out loud.
- **Option B:** narrow `archive_dir` to pack only `collect_hashed_files`. Unifies the two, and
  **changes every existing `archive_digest`** — same re-derivation event as 5b/5c option B, and
  it changes what a buyer receives (they'd stop getting the bundle's non-Harbor files).

I recommend A, and I'd note that A and B could be combined with 5c-B into one deliberate
"archive format v2" decision rather than three separate near-misses.

### Assumptions I would otherwise make silently

- **I would assume `tasks.archive_digest` becomes the digest of the *manifest blob*, not of a
  tar.** It stays non-null, stays a real address, and the docstring's "an address, not an
  identity" stays true. Breaks: if it is expected to remain a tar digest, every materialisation
  has to happen at write time and the storage saving evaporates.
- **I would assume hardlink-into-the-store is attempted and silently falls back to copy**, and
  that a hardlink from the store into the corpus means **the corpus and the store share
  inodes** — so a `rm -rf .ge-data` that follows links, or a corpus edit that writes in place
  rather than replacing, corrupts the other side. This is a genuine footgun and I would use
  copy-on-different-filesystem plus **reflink where available** (`clonefile` on APFS, which
  this machine is), never a bare hardlink into a tree we do not own.
- **I would assume the per-file CAS shares `.ge-data/blobs` with the existing archive blobs**,
  under the same `sha256/<aa>/<bb>/<hex>` layout, so a file blob and an archive blob are
  indistinguishable by path. That is fine for correctness (both are content-addressed) but it
  makes "how much of the store is bundles vs files" unanswerable. I would add a second root
  (`.ge-data/files/`) or a prefix.
- **I would assume `put_dir` keeps its current signature and a *new* port method
  (`put_tree` / `put_dir_by_reference`) is added**, since the README rule forbids importing a
  concrete adapter into application code but permits extending the port.
- **I would assume the mode is chosen by the *caller* (corpus ingest opts in), not by the
  adapter sniffing the path.** The scope says authored submits keep archiving; that has to be
  an explicit argument, or the two paths will drift.
- **I would assume the 71 GB of existing blobs is left in place** and a cleanup is a follow-up
  ticket, per the scope's "Not in".
- **I would assume nothing re-verifies stored file bytes on read.** Content addressing makes
  corruption detectable but nobody checks unless asked; a `--fsck` mode is out of scope.
- **I would assume `size_bytes` in the report now means "bytes newly written", not "bytes in
  the bundle".** With dedup these diverge by 14×, and the CLI's `bytes stored X.XX GB` line
  becomes meaningless if it keeps summing logical size.

### Ticket defects

- Acceptance's "under 5 GB for 100 tasks" is below the 5.31 GB floor of the recommended
  design (5a). This is the defect most likely to cause rework.
- "it is the same manifest Harbor's digest is already computed over" — not the same file set
  (5d).
- The round-trip acceptance is unachievable for hardlinked trees without an explicit decision
  (5c).
- The Notes say "The hardlink/logical-size facts are documented in `ingest.py`'s module
  docstring (~line 50)". Correct — it is at lines 50–60 and says 168 GB, which I confirm
  exactly (168.1 GB).
- "294 of 480 tasks have already produced a **72 GB** `.ge-data/blobs`" — measured 71 GB. Close
  enough, but 306 blob files for 294 tasks means ~12 blobs are not task archives (build
  context, etc.); the per-task average should be computed from task blobs, not from the
  directory total.
- The scope does not mention `routers/tasks.py` or `routers/bundles.py`, both of which read
  `archive_digest` and both of which change behaviour under option 2 (5b).

### File ownership

- `packages/ge-core/src/ge_core/ports/storage.py`
- `packages/ge-core/src/ge_core/adapters/local_storage.py`
- `services/api/src/ge_api/services/bundles.py` — **collision with 004**
- `services/api/src/ge_api/services/ingest.py` — **heavy collision with 003, 004**
- `services/api/src/ge_api/routers/tasks.py` and `routers/bundles.py` — if `bundle_url` and the
  integrity check must keep working (they should)
- `packages/ge-core/tests/test_local_storage.py` — **collision with 001**
- `services/api/tests/test_corpus_ingest.py` — **collision with 003, 004, 013**
- **Migration: probably yes.** Any new column (`content_manifest_digest`, `source_path`,
  `verified_at`, or making `archive_digest` explicitly nullable-with-reason) is a new alembic
  revision. `archive_digest` is *already* nullable with a format CHECK, so option 2 needs no
  migration; option 1 likely does.
- Shared mutable state: `.ge-data/blobs` (71 GB) and the `ge` database.

---

## 006 — Full corpus ingest

### Blocking questions

**6a. What is the expected row count after the run — 480 or 724?** See 3c. The acceptance
checks `count(distinct (org,name)) = 480`, which passes either way, but
`select count(*) from tasks where provenance='benchmark_reference'` returns 724 under the
recommended 003 disposition. Someone reading 724 without 3c's context will call it a bug. The
number belongs in this ticket's acceptance explicitly, not just in 003's PR.

**6b. `--extra-image` interns an image but never links it to any task. Is that the intent?**
Right now `environment_images` has 2 rows and `task_environment_images` has 50 — **all
`role='agent'`**. `_link_images` only creates links for images a bundle *declares*
(`[environment] docker_image` and `[verifier.environment] docker_image`), and no apex
`task.toml` declares a verifier image (separate-verifier mode builds it from `tests/`). So
`--extra-image apex-agents-grader:0.2.0` produces exactly one `environment_images` row and
**zero** `task_environment_images` rows, forever.

The acceptance asks for "at least 480 `task_environment_images` rows" — satisfied by the 480
agent links. But if anyone expects the grader image to be *linked* to tasks, it will not be,
and the "what does this package require" query 5.3e motivates will be incomplete. Recommend:
state in acceptance that the grader is dataset-scoped, not task-scoped, and that 480 (not 960)
is the expected link count.

**6c. Only 50 of the 294 existing rows have image links. Does 006 repair the other 244?**
`_link_images` *is* called on the `already_indexed` path (`ingest.py:593`), with a comment
saying exactly that this makes a re-run "a repair rather than a no-op". So a full re-run should
backfill them. But under 003's manifest refresh those 244 rows are no longer reachable by
manifest digest — the run will create *new* v2 rows and link those, leaving the 244 v1 rows
permanently link-less. That is probably fine (they are superseded), but the acceptance's
`count(*) from task_environment_images` will read 480, not 724, and that asymmetry should be
stated rather than discovered.

### Assumptions I would otherwise make silently

- **I would assume "kill the process mid-run" means SIGINT/SIGTERM, not SIGKILL.** The runner
  path installs a process-group kill for `harbor run`; ingest has no signal handling at all, so
  SIGTERM aborts mid-transaction and only the last `--commit-every 25` boundary survives. That
  is the designed behaviour and it *is* resumable — but "no duplicate rows" holds because of
  the `uq_tasks_digest` unique constraint plus the `:585` lookup, not because of transaction
  care. I would demonstrate it rather than assert it.
- **I would assume the third "idempotency" run is expected to print `existing=480`, and that
  the CLI's actual label is `already indexed`, not `existing`.** `_print_dataset_report` prints
  `already indexed    N`. The acceptance quotes `ingested=0 existing=480 failed=0`, which is the
  *log* line format (`ingest_dataset`'s progress logger), not the report. Both exist; the PR
  should quote the right one.
- **I would assume docker must be running** for image resolution, and that `--no-images` is not
  used, since the acceptance requires a resolved digest.
- **I would assume `apex-agents-env:0.2.0` still resolves.** It currently does, via
  `local_image_id` — meaning **the image exists only on this machine and names no registry**.
  The CLI already prints a `NOT PORTABLE` warning for exactly this. If that image is ever
  pruned from the local docker daemon, 006 becomes unrepeatable and 015 becomes unrunnable.
  Worth a line in the PR recording the current image ID.
- **I would assume the run is done *after* 005 lands**, per the dependency, and that running it
  before would consume ~116 GB. There is 2.6 TB free, so it would not fail — it would just be
  the mistake 005 exists to prevent, silently.
- **I would assume "one clean full import" does not mean truncating `tasks` first.**

### Ticket defects

- The Notes say "482 entries exist under `tasks/`; two are `README.md` and `dataset.toml`, not
  tasks." Verified exactly correct.
- The acceptance's `ingested=0 existing=480 failed=0` string does not match
  `_print_dataset_report`'s output labels (see assumptions).
- The dependency on 003 means the row count in acceptance is under-specified (6a).
- No acceptance criterion covers `validity_gate_results` — 294 exist today, one per task; a
  480-task ingest should produce one per new row. Cheap to add, and it is the one table that
  would silently go out of sync.

### File ownership

- **No source files necessarily.** This is an operation plus a recorded run.
- `README.md` or a `notes/` run record — **collision with 002, 003**
- Possibly `services/api/tests/test_corpus_ingest.py` for the resumability/idempotency tests —
  **collision with 003, 004, 013**
- Shared mutable state, heavily: the `ge` database (all task-related tables) and
  `.ge-data/blobs`. **006 cannot run concurrently with 003, 004, 005, or 013** against the same
  database. This is the cluster's real serialization point, and it is not a file collision, so
  a file-based collision table will miss it.
- No migration.

---

## 013 — Backfill Harbor job runs

### Blocking questions

**13a. The job directory the ticket names is the wrong one, and the acceptance is
unachievable against it.** I checked both:

```
/Users/djb/Projects/datasets/data/harbor/jobs/   3 job dirs, 1 trial total
                                                 (2 dirs contain only job.log)
/Users/djb/Projects/datasets/jobs/               20 job dirs, 45 trial dirs with lock.json,
                                                 42 trial result.json, 40 verifier/reward.json
```

The 8 trials already in the database came from `/Users/djb/Projects/datasets/jobs/2026-08-17__15-41-37`
(its 8 trial names match the DB rows exactly). The ticket's path holds a *different*, unrelated
job (`world425-jrf-01__w6ULzrH`).

So the acceptance — "Trial and reward counts must exceed today's 8 and 16 **and match the
number of `result.json` documents on disk**" — is unachievable as written: the named directory
holds 2 `result.json` files against 8 existing trial rows. Against the real directory it is
achievable (42 trial results). **Recommendation: retarget every path in this ticket to
`/Users/djb/Projects/datasets/jobs/`, and state the expected end state as ~42 trials.**

**13b. The acceptance loop crashes on the first job directory.** `ingest_job` raises
`IngestError(f"no {RESULT_JSON} at {job_dir}")` when there is no job-level `result.json`
(`ingest.py:1073-1074`), and `2026-08-17__14-04-15/` has none — it contains only `job.log`.
The loop as written (`for d in .../*/; do uv run … job "$d"; done`) prints
`error: no result.json …`, exits 2, and — because there is no `set -e` — keeps going, so it
*works* but the PR evidence will contain a scary error nobody expected.

- **Option A (recommended):** skip directories with no `result.json` in the loop, and note in
  the PR that 1 of 20 job dirs is an aborted run with no result document.
- **Option B:** make `ingest_job` treat a missing job `result.json` as a reported skip rather
  than a raise. That changes an API contract for a corpus artifact and I would not do it here.

**13c. `credential_source` needs a migration, and its allowed values are unspecified.** Verified:
`cost_attribution` has no such column. §5.3c names three tiers — platform-metered, BYO
subscription, BYO API key — and says "a trial with `byo_*` provenance is ineligible for
delivery". The prefix `byo_` implies values like `platform`, `byo_subscription`, `byo_api_key`.

- **Option A (recommended):** a Postgres enum `credential_source` with exactly those three
  values, nullable (every existing row and every corpus job predates the concept and genuinely
  does not know). Nullable-means-unknown is honest; defaulting to `platform` would assert
  eligibility for delivery about trials nobody metered.
- **Option B:** a plain `text` column with a CHECK. Cheaper to extend, weaker to query.

I recommend A, matching how `task_provenance` and `review_state` are already modelled. Note
this makes 013 a **schema-changing ticket**, which affects its `S` estimate and its collision
profile.

**13d. Where does the value come from for a backfilled corpus job?** Harbor's
`result.json` does not record which credential paid. All 20 job dirs are local runs with
`codex` as the agent. So every backfilled row gets NULL. The ticket says "assert a
`cost_attribution` row per costed trial, **with `credential_source` recorded**" — that
assertion cannot pass on backfilled data. Recommend: 013 adds the column and asserts it is
*writable and round-trips* (via a synthetic fixture), and explicitly records that backfilled
corpus trials carry NULL. The §5.3c submission-time check has no home yet, which the tickets
README already flags as spec gap 3.

### Assumptions I would otherwise make silently

- **I would assume the "3 of 8 trials resolve" number is the pre-006 baseline and will rise
  after 006, but not to 100%.** I measured 3 of 8 resolving today. The 5 that do not carry
  digests from *before* the harness edit, so they will resolve only if the pre-edit v1 rows are
  kept (003's option A) — under 003 option C (delete v1) they resolve to **zero**. That is a
  direct, unstated coupling between 003's disposition decision and 013's headline metric.
- **I would assume `_ensure_submission` gives each of the 20 job dirs its own
  `job_submissions` row**, keyed on Harbor's job id. I verified all 19 job dirs with a
  `result.json` carry distinct UUIDs, so no collision. Breaks: if two dirs shared an id, their
  trials would merge into one job.
- **I would assume the fixtures for the tolerant paths are built in `tmp_path`, not pointed at
  the real corpus** — but I would *derive* them from
  `2026-08-17__16-21-14/`, which has 8 trial dirs and only 5 results, i.e. 3 genuine
  `incomplete` cases already sitting on disk. That is a better fixture than a synthetic one and
  nobody has noticed it exists.
- **I would assume "`harbor_payload` round-trips the document verbatim" tolerates key
  reordering** (it is `jsonb`, so key order is not preserved) and means "same parsed value".
  Breaks: a test comparing raw strings fails for a reason that has nothing to do with ingest.
- **I would assume the re-run idempotency check counts `trial_rewards` too.** `_ingest_rewards`
  deletes-then-inserts, so the count is stable but every row gets a new identity on each run.
  If anything ever references a reward row, that is a problem; today nothing does.
- **I would assume `services/worker/tests/test_ingest.py` is the right home** — it already has
  23 tests covering promoted columns, reward flattening, step namespacing, idempotency,
  digest resolution, and cost attribution, including
  `test_cost_is_attributed_per_trial_and_deduplicated`. Much of what 013's scope asks to
  "assert" is **already asserted there**; the genuinely new work is the corpus-scale run, the
  `credential_source` column, and the two incomplete-path fixtures.

### Ticket defects

- Job directory path is wrong (13a). Every path in Context, Scope, and Acceptance needs
  retargeting.
- The acceptance's "match the number of `result.json` documents on disk" is unachievable
  against the named directory (13a) and needs restating as ~42 against the real one.
- "the database holds 8 trials and 16 reward rows, while `…/data/harbor/jobs/` holds several
  job directories" — implies disk holds more than the DB. Against the named path the DB holds
  more. Against the real path, disk holds 42 and DB holds 8, so the point stands once the path
  is fixed.
- The acceptance loop hits an `IngestError` on 1 of 20 dirs (13b).
- "if the column does not exist yet, add it here, **it is one column**" understates it: it is a
  column *plus a Postgres enum type* plus a migration plus an ORM change plus a write path
  (13c), and the value is unavailable for every row this ticket backfills (13d). The `S`
  estimate looks light.
- All code line citations verified exact: `ingest.py:1028`, `:1144`, `:1192`;
  `results.py:95`, `:212`, `:314`; `db/tables/harbor.py`, `db/tables/ledger.py`.
- The Notes' claim that `lock.json` is the only durable digest source is verified correct —
  `_lock_task_digest` is merged in by `read_trial_results` and `_digest()` validates the
  `sha256:<64hex>` shape before use.

### File ownership

- **New alembic migration:** `services/api/migrations/versions/<ts>_credential_source.py`
  (plus the enum type). **The only ticket in this cluster that certainly adds a migration.**
- `services/api/src/ge_api/db/tables/ledger.py` (`CostAttribution`)
- `services/api/src/ge_api/services/results.py` (write the column)
- `services/worker/tests/test_ingest.py`
- `services/api/tests/test_corpus_ingest.py` — **collision with 003, 004, 005, 006**
- Possibly `services/worker/tests/harbor_fixtures.py` (shared fixture module)
- Shared mutable state: the `ge` database. Depends on 006 having run.

---

## Cross-ticket collision summary

| File | 001 | 002 | 003 | 004 | 005 | 006 | 013 |
|---|---|---|---|---|---|---|---|
| `services/api/src/ge_api/services/ingest.py` | | | ✓ | ✓ | ✓ | | |
| `services/api/src/ge_api/services/bundles.py` | | | | ✓ | ✓ | | |
| `services/api/src/ge_api/cli.py` | | | ✓ | ✓ | | | |
| `packages/ge-core/src/ge_core/adapters/local_storage.py` | | | | | ✓ | | |
| `packages/ge-core/src/ge_core/ports/storage.py` | | | | | ✓ | | |
| `services/api/src/ge_api/routers/{tasks,bundles}.py` | | | | | ✓ | | |
| `services/api/src/ge_api/services/results.py` | | | | | | | ✓ |
| `services/api/src/ge_api/db/tables/ledger.py` | | | | | | | ✓ |
| `services/api/tests/test_bundles.py` | ✓ | ✓ | | | | | |
| `services/api/tests/test_corpus_ingest.py` | | | ✓ | ✓ | ✓ | ✓ | ✓ |
| `packages/ge-core/tests/test_local_storage.py` | ✓ | | | | ✓ | | |
| `services/worker/tests/test_ingest.py` | | | | | | | ✓ |
| `packages/ge-core/pyproject.toml` | | ✓ | | | | | |
| `README.md` | | ✓ | ✓ | | | ✓ | |
| alembic migration | | | | | maybe | | **yes** |
| **`ge` database (shared state)** | | | ✓ | ✓ | ✓ | ✓ | ✓ |
| **`.ge-data/blobs` (shared state)** | | | | | ✓ | ✓ | |
| **outside repo: `datasets/.../dataset.toml`** | | | ✓ | | | | |

Three things a file-based collision table will miss:

1. **`ingest.py` is the wave's hot spot** — 003, 004, and 005 all rewrite `ingest_dataset` /
   `_ingest_one_task`. Three worktrees editing the same two functions will not merge cleanly.
   Recommend landing 003 → 004 → 005 in strict sequence in that file, or having one worktree
   own it for all three.
2. **The database is shared mutable state across every ticket in the cluster.** 003 mutates
   task rows, 006 rewrites the whole table, 013 adds a column and rows. These cannot run
   concurrently against the same `ge` database regardless of which files they touch. Each
   worktree needs its own database, or the wave needs a serialization order.
3. **003 edits a file in a different repository** (`datasets/.../dataset.toml`) which no
   worktree of `general-environments` contains, and the edit is not reversible from within this
   repo.
