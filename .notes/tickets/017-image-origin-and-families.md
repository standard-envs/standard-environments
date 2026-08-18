---
id: 017
title: Image origin — distinguish imported, platform, and composed images
spec: "D16, §5.3e, §5.3f (amends)"
depends_on: [012]
estimate: S
---

## Context
§5.3e was written against a single corpus and says "one shared image". That generalizes
badly. Three distinct kinds of image are now in play and the schema cannot tell them apart:

1. **imported** — arrives with a converted corpus (`apex-agents-env:0.2.0`). We did not build
   it, we cannot rebuild it without the conversion, and its five-verb behaviour is whatever
   the converter happened to implement.
2. **platform** — ones we build and maintain (`ge-minimal`, and whatever base images the app
   catalog offers). Rebuildable from a context in this repo.
3. **composed** — built on demand from a contributor's MCP selection (018). Ephemeral in
   principle, cached by build-spec digest in practice.

Every future corpus adds at least one row of kind 1. Every authoring session may add one of
kind 3. Without the discriminator, "which images must I ship to run this suite" and "which
images are ours to patch when a CVE lands" are both unanswerable queries, and the app catalog
has nothing to filter on.

## Scope
In:
- `image_origin` enum (`imported` | `platform` | `composed`) on `environment_images`,
  `NOT NULL`, no default — every insert path must state which it is, because a defaulted
  value here is a wrong answer that looks like an answer.
- `corpus` / dataset attribution: nullable FK from an imported image to the corpus that
  brought it, so "what does the apex suite need" is a join, not a grep.
- Backfill the existing rows: apex's agent and grader images are `imported`.
- Amend §5.3e in SPEC.md — replace "one shared image" with "one shared image *per corpus*",
  and state the three origins.

Not in:
- Building any composed image (018).
- CVE scanning or patch workflow — origin is the field that makes it possible, not the work.

## Acceptance
```
psql -U ge -d ge -c "select image_origin, count(*) from environment_images group by 1"
```
returns `imported | 2` after backfill, and inserting a row without `image_origin` fails.

```
uv run pytest services/api/tests/test_environment_images.py -q
```
passes, including a test that asserts an image can be traced to its corpus and that a
`composed` image is *not* required to have one.

## Notes
- `EnvironmentImage` docstring (`services/api/src/ge_api/db/tables/catalog.py:333`) already
  argues why identity-and-provenance-only is right. Origin is the missing provenance axis.
- 012 certifies *capability* (the five verbs). This ticket records *lineage*. Both are needed:
  an imported image can be certified and still be unpatchable by us.

## Review

Implemented. Python half of `make check` green: `uv run ruff check .` → **All checks passed**,
`uv run ruff format --check .` → **227 files already formatted**,
`uv run pytest packages services cli -q -m "not docker"` → **668 passed, 3 deselected,
1 warning in 28.60s**. (Web half not run — `web/src/lib/identity-store.test.ts` is 019's and
red; nothing in this ticket touches `web/`.)

### The schema

```
environment_images
  image_origin              image_origin  NOT NULL, no default, indexed
  imported_from_dataset_id  uuid NULL  -> datasets.dataset_id  ON DELETE SET NULL, indexed
  CHECK ck_environment_images_only_imported_images_have_a_corpus
        (imported_from_dataset_id IS NULL OR image_origin = 'imported')
```

`ImageOrigin` is a `StrEnum` in `ge_core.models.catalog` beside `ImageDigestSource`
(`imported` | `platform` | `composed`). Migration `017a1b2c3d4e`, `down_revision`
`012a1b2c3d4e`; `_ORIGIN.drop(..., checkfirst=True)` in `downgrade()`, one head, round trip
green.

**The axis is rebuildability, not authorship of the bytes** — and that is a widening of the
ticket's own wording, made deliberately. The ticket defines `imported` as "arrives with a
converted corpus", which leaves `python:3.12-slim` (pulled by 012 as the negative control)
with no legal value in a three-member enum. Defining `imported` as *came to us built, not
rebuildable from a context in this repo* covers both, and it is the definition the two
motivating questions actually want: what a CVE response needs to know is whether we can
rebuild, not who converted. The corpus attribution is therefore nullable on imported rows and
means "no corpus behind it" rather than "unknown". A fourth enum value was rejected — SPEC
§5.3e now states three origins, and inventing a fourth is the principal's call, not mine.

### Backfill

```
$ psql -U ge -d ge -c "select image_origin, count(*) from environment_images group by 1"
 image_origin | count
--------------+-------
 platform     |     1
 imported     |     4
(2 rows)
```

**This is `imported | 4`, not the ticket's `imported | 2`, and the ticket's number was right
when it was written.** The harvest counted 2 rows; 012 then added three — a second
`apex-agents-env:0.2.0` digest (the mutable-tag finding), `ge-minimal:0.1.0`, and
`python:3.12-slim`. Every row is classified from what the database records:

```
$ psql -U ge -d ge -c "select reference, image_origin, imported_from_dataset_id from environment_images order by image_origin, reference"
        reference         | image_origin |       imported_from_dataset_id
--------------------------+--------------+--------------------------------------
 apex-agents-env:0.2.0    | imported     |
 apex-agents-env:0.2.0    | imported     | 7e3ee9d9-5316-4d26-a4d5-281cd45ff355
 apex-agents-grader:0.2.0 | imported     | 7e3ee9d9-5316-4d26-a4d5-281cd45ff355
 python:3.12-slim         | imported     |
 ge-minimal:0.1.0         | platform     |
(5 rows)
```

`platform` comes from an enumerated list of the repositories this repo builds
(`ge-minimal`, `ge-verifier` — one per directory under `images/`), never from a `LIKE 'ge-%'`
pattern: a prefix match would claim ownership of any image someone names `ge-something`.
Everything else is `imported`, which is the safe direction — mislabelling one of ours as
imported raises a false alarm someone corrects, while the opposite means a CVE lands and we
believe we can rebuild bytes we do not have.

**Corpus attribution is derived from a recorded fact, not from a name.** Ingest writes the
build-context component and the image rows in one run, and both `registry_components.org` and
`datasets.org` come from the same `dataset.toml` — so the backfill joins on `org` through
`build_context_component_id`. Matching `repository LIKE 'apex%'` against a dataset named
`apex-agents/apex-agents` would have been a guess dressed as a query. The consequence is
visible above and is correct: the **second** `apex-agents-env:0.2.0` digest gets NULL, because
no ingest ever interned it — it exists only because 012's checker met different bytes under
the same tag four hours later.

The join the ticket exists to make possible:

```
$ psql -U ge -d ge -c "select d.name as corpus, ei.reference, ei.image_origin, pg_size_pretty(ei.size_bytes) as size from environment_images ei join datasets d on d.dataset_id = ei.imported_from_dataset_id order by ei.reference"
         corpus          |        reference         | image_origin |  size
-------------------------+--------------------------+--------------+---------
 apex-agents/apex-agents | apex-agents-env:0.2.0    | imported     | 5168 MB
 apex-agents/apex-agents | apex-agents-grader:0.2.0 | imported     | 1057 MB
(2 rows)
```

The grader is the point. No task declares it (`task_environment_images` has 50 rows, all
`role = agent`), so the obvious "what does this suite need" query — through the task links —
returns an answer confidently short by exactly the image that grades everything. This FK is
the only edge that reaches it. `test_the_grader_is_reachable_only_through_the_corpus_attribution`
asserts the premise and the fix together.

### The ingest path, verified against the real 480-task corpus

**Unplanned and better than the backfill.** While this ticket was finishing, 006 dropped the
database and ran the full corpus ingest. Every `environment_images` row in the live index is
therefore now written by the *go-forward* path -- `ImageCache(origin=ImageOrigin.IMPORTED)`
and `attribute_to_dataset()` -- rather than by this migration's backfill, against 480 real
tasks:

```
$ psql -U ge -d ge -c "select image_origin, count(*) from environment_images group by 1"
 image_origin | count
--------------+-------
 imported     |     2
(1 row)

$ psql -U ge -d ge -c "select reference, image_origin, imported_from_dataset_id from environment_images order by reference"
        reference         | image_origin |       imported_from_dataset_id
--------------------------+--------------+--------------------------------------
 apex-agents-env:0.2.0    | imported     | 810820b2-b69f-4e76-a96d-cc17bcbd5d5a
 apex-agents-grader:0.2.0 | imported     | 810820b2-b69f-4e76-a96d-cc17bcbd5d5a
(2 rows)

$ psql -U ge -d ge -c "select dataset_id, name, task_count from datasets"
              dataset_id              |          name           | task_count
--------------------------------------+-------------------------+------------
 810820b2-b69f-4e76-a96d-cc17bcbd5d5a | apex-agents/apex-agents |        480
(1 row)
```

Both images classified, both attributed, `imported | 2` exactly as the ticket's acceptance
wrote it -- and the grader attributed despite no task declaring it, which is the whole point of
the FK. The backfill evidence below is from the pre-rebuild database and still stands as
evidence of the *migration*; this is evidence of the *code*.

### No default, demonstrated

```
$ psql -U ge -d ge -c "insert into environment_images (reference, repository, tag) values ('ge-nameless:0.1.0', 'ge-nameless', '0.1.0')"
ERROR:  null value in column "image_origin" of relation "environment_images" violates not-null constraint
EXIT=1

$ psql -U ge -d ge -c "insert into environment_images (reference, repository, tag, image_origin, imported_from_dataset_id) values ('ge-wrong:0.1.0','ge-wrong','0.1.0','platform','7e3ee9d9-...')"
ERROR:  new row for relation "environment_images" violates check constraint "ck_environment_images_only_imported_images_have_a_corpus"
EXIT=1
```

### Q17.1 and Q17.2, answered

- **Q17.1 (what the corpus FK points at).** Took **A** as recommended: FK to
  `datasets.dataset_id`, filled by a post-pass after `_upsert_dataset` returns, ingest ordering
  untouched. `ImageCache.attribute_to_dataset(dataset_id)` owns it — five lines in the file
  003/005/006 are all editing. The version-specific semantics are documented on the column:
  this names *the manifest version that introduced the image*, and an existing attribution is
  never overwritten, so a regenerated manifest does not steal the record from the one that
  actually brought the image in.
- **Q17.2 (caller or inferred).** Took **A**: `ImageCache(session, origin=...)` is a required
  keyword with no default. **The harvest's premise that there is exactly one insert path is now
  stale** — 012 added a second at `services/image_contract.py:939`, where a contract check
  creates a row for an image not yet in the index. That path takes `origin: ImageOrigin | None`
  as a *required* keyword: `None` is legal and means "I am not prepared to state one", which is
  honest for a checker annotating an already-indexed image and an error for one that would have
  to create the row. A capability check does not get to invent lineage as a side effect.

### The CLI, all four paths run for real

```
$ uv run python -m ge_api.cli image check python:3.12-slim          # already indexed
EXIT=1  (contract_ok false — recorded, no --origin needed)

$ uv run python -m ge_api.cli image check alpine:3.20               # not indexed, no flag
EXIT=2
not recorded: alpine:3.20 is not in the index, so recording this check would create its
row -- and a row cannot be created without stating where the image came from. Pass an
origin (`--origin imported|platform|composed`), or `--no-record`.

$ uv run python -m ge_api.cli image check alpine:3.20 --origin imported
EXIT=1
 alpine:3.20 | imported | f

$ uv run python -m ge_api.cli image check alpine:3.20 --origin platform
EXIT=2
not recorded: alpine:3.20 is recorded as imported and you said platform. Lineage is not a
checker's to rewrite: fix the caller, or fix the row, but do not let a capability check
decide whose image this is.
```

`--origin` is required only on the create path rather than always, so 012's acceptance command
(`image check apex-agents-env:0.2.0`) still runs verbatim. The `alpine:3.20` row was deleted
after the demonstration; the counts above are post-cleanup.

### Ticket defects, dispositions

1. **`depends_on: [012]` was schedule-only, and the harvest was right.** Nothing here reads a
   012 column. It cost nothing in the end because 012 landed first anyway, but the real
   coupling is migration ordering — `down_revision` is `012a1b2c3d4e`.
2. **Acceptance `imported | 2` amended to `imported | 4, platform | 1`**, with the three rows
   012 added named above. The *shape* of the criterion held: every row is classified, none by
   default.
3. **"Amend §5.3e in SPEC.md points outside this repo"** — not a problem in this run; the
   agent had both trees. §5.3e is amended at
   `/Users/djb/Projects/studio/.notes/NEXT-GEN/SPEC.md`: the heading now reads "one shared
   image **per corpus**", and a new paragraph states the three origins, the rebuildability
   axis, the no-default rule, and that origin (lineage) and §5.3f certification (capability)
   are independent. §11 rulings untouched.

### Findings beyond the ticket

**1. 012's certification data is gone from the live database, and this ticket did not do it.**
Every `contract_ok`, `contract_checked_at`, and `contract_version` is NULL and
`environment_image_contract_checks` has **0 rows**, while the image rows themselves are the
original ones (same `image_id`, same `resolved_at`). This was already true before this
ticket's migration ran. The cause is almost certainly the integrator rebasing 012's
`down_revision` from `e7a2c8b41f36` onto `007a1b2c3d4e`: applying that requires downgrading
past 012 and back up, and 012's `downgrade()` drops the three columns and the child table. The
schema is intact and correct; only the recorded verdicts are lost, and re-running
`image check` restores them. **Worth someone's attention as a general property of this wave:**
any rebase of a migration that has already been applied to the live database silently discards
whatever that migration's `downgrade()` drops.

**2. `services/api/tests/test_migrations.py::test_expected_tables_exist` does not list
`environment_images`, `task_environment_images`, or `environment_image_contract_checks`** in
its category B set, so three category-B tables are outside the "listed explicitly rather than
counted" guarantee that test exists to provide. Not fixed here — that file is contested (007,
019) and this is not 017's rule to change.

**3. R31 confirmed, twice — and since fixed.** `test_migration_round_trips` and
`test_schema_matches_models` both failed on a first run and both passed in isolation seconds
later, the second reporting a `validity_gate_runs` table that belonged to 010's in-flight model
edit. Rule 10 (per-agent test databases, `02b7427`) landed while this ticket was finishing.
Adopted here: `GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_017`,
re-verified **682 passed, 3 deselected** with no interference.

**One snag worth passing to the other two agents:** the `ge` role **cannot create databases**
(`ERROR: permission denied to create database`), so `export GE_API_TEST_DATABASE_URL=...` alone
produces 273 fixture errors rather than a clean run. The database has to be created first by a
superuser — `createdb -O ge ge_test_NNN` as the local login role works.

### R32 and the `composed` origin

R32 was clarified after this ticket started: a contributor's MCPs and components are private
until they publish **and** the submission clears security review — both conditions, never
either. **Nothing written here contradicted it** — neither the enum, the SPEC paragraph, nor
`patchable_images()` made any claim about how a composed image becomes shareable. But 018 will
read the `COMPOSED` docstring as its brief, so the destination is now stated there with both
conditions, and repeated in the SPEC §5.3e bullet.

Worth being precise about what that does and does not mean: **`image_origin` is the field a
visibility rule will read, not the rule.** Nothing in this schema enforces R32 and nothing
should yet — the security review is P3 and undesigned, and a half-built gate is worse than a
recorded fact and no gate. `composed` is the only origin with a contributor behind it, which is
why it is the only one for which "who may see this image" is a question at all: imported and
platform images are the platform's, and their visibility is an operator matter.

### Deferred, with reasons

- **`EnvironmentImageRead` / OpenAPI: no change, as predicted.** There is still no
  environment-image route, so nothing in `schemas.py` or `routers/` exposes origin. When one
  arrives it should carry `image_origin`, because "which images does this package need" is a
  question an API caller has as much as an operator.
- **Nothing enforces origin at run time.** Like 012's certification, this records and does not
  refuse. No path checks that a composed image was actually composed, and nothing stops a
  platform row being written for an image with no context under `images/`. The column is the
  fact a future enforcement reads; the enforcement is not in scope.
- **`ge-verifier` is in the platform list but has no row yet** — nothing has ingested or
  checked it. Included in the migration's enumeration so the first row that appears is
  classified correctly rather than landing as `imported`.
- **CVE scanning and the patch workflow are out of scope, per the ticket.**
  `services/images.py:patchable_images()` is the query that makes them possible; it has no
  caller yet.
