---
id: 006
title: Ingest all 480 apex tasks — resumable, idempotent, and measured
spec: "§8.6, §5.3d, §5.3e, §7.1 category C"
depends_on: [003, 004, 005]
estimate: M
---

## Context
The index holds 244 of 480 tasks, half of them now stale. Once the manifest is honest (003),
verification is sampled (004), and storage stops copying world bytes (005), the corpus can
be imported in one pass — and the import needs to be provably resumable and idempotent
rather than assumed so, because it is measured in tens of minutes and gets interrupted.

## Scope
In:
- One clean full import of all 480 tasks at `provenance = benchmark_reference`.
- Prove resumability: kill the process mid-run, re-run, and confirm the second run skips
  what the first finished and finishes the rest, with no duplicate rows.
- Prove idempotency: a third full run writes zero new task rows and reports 480
  `already_indexed`.
- Environment-image linking must survive both: every task links to `apex-agents-env:0.2.0`
  resolved to a `sha256:` digest, and the grader image is recorded via `--extra-image`.
- Record the run's numbers in the PR: elapsed time, bytes stored, digest sample rate,
  unresolved images.

Not in:
- Running or grading any of them (011, 015).
- Promoting anything to a listing. `benchmark_reference` provenance is enforced by
  `LISTING_PROVENANCE_TRIGGER` and must stay that way.

## Acceptance
```
uv run python -m ge_api.cli dataset \
  /Users/djb/Projects/datasets/data/harbor/apex-agents/tasks \
  --commit-every 25 \
  --extra-image apex-agents-grader:0.2.0
```
then
```
psql -U ge -d ge \
  -c "select count(*) from tasks where provenance='benchmark_reference'" \
  -c "select count(distinct (org,name)) from tasks" \
  -c "select count(*) from task_environment_images" \
  -c "select reference, resolved_digest is not null as resolved from environment_images"
```
must show 480 distinct `(org, name)`, at least 480 `task_environment_images` rows, and
`apex-agents-env:0.2.0` resolved to a digest.

Re-running the same command immediately afterwards must print
`ingested=0 existing=480 failed=0` and add zero rows (compare `select count(*) from tasks`
before and after).

## Notes
- CLI: `services/api/src/ge_api/cli.py`, `ge-ingest dataset` — flags already include
  `--limit`, `--dry-run`, `--commit-every`, `--allow-digest-drift`, `--extra-image`,
  `--provenance`.
- Resumability mechanism is `commit_every` plus the digest lookup at
  `services/api/src/ge_api/services/ingest.py:585`; the docstring at `:427` explains why the
  default is `None` and why the CLI passes a value.
- Image resolution memoizes per reference (`ImageCache`, `ingest.py:743`) — 480 tasks cost
  one `docker image inspect`, not 480.
- 482 entries exist under `tasks/`; two are `README.md` and `dataset.toml`, not tasks.

## Amendment — the package, not just the bundles

Extends the scope before the run. The trigger was an audit reading

| component | `du -sh` | files | indexed? |
|---|---|---|---|
| `tasks/` | 11 GB | 85,253 | yes |
| `world/` | 11 GB | 5,896 | **no** |
| `environment/` | 40 MB | 2,614 | build context only |
| `build.sh`, `unpack-world.sh`, `serve-source.sh` | — | 3 | **no** |

concluding that we index about half the dataset and that a recipient "cannot run any of
the 480 bundles". Both halves of that need correcting before they drive a design, and the
correction is what this amendment is for. The conclusion — store the whole package —
survives; the reasoning does not.

### The 11 GB of `world/` is not missing. It is the same 11 GB.

`du` deduplicates hardlinks only *within one invocation*. Run separately per directory and
each counts the shared inodes again:

```
$ du -sh tasks; du -sh world/worlds
 11G	tasks
 11G	world/worlds
$ du -shc tasks world/worlds world/task_files
 11G	tasks
  0B	world/worlds
  0B	world/task_files
 11G	total
```

`unpack-world.sh` says why in its own header — "tasks hardlink rather than copy, so the
on-disk total stays at one copy no matter how many of the 480 tasks share a world". The
generator hardlinks each task's `environment/` out of a world tree. A spot check on
`128-jr-1`, which declares `world_941eba667ba842f59662864b13b0554b`, finds the task file and
the world file are literally the same inode (`ino=68195774`, `links=17`).

Exhaustively, by inode set:

```
tasks/   files= 85254  logical= 169.51 GB  unique inodes= 10758  unique bytes= 11.99 GB
world/   files=  5896  logical=  11.96 GB  unique inodes=  5896  unique bytes= 11.96 GB

world inodes NOT already present in tasks/: 0 files, 0.000 MB
```

**Zero of 5,896.** A hardlink is the strongest available proof of byte identity, and layers
key on content, so every byte of `world/` is already in the store once the 480 bundles land.
The predicted marginal cost of adding `world/` to the package is 0 bytes, and §12's layer
store is what makes that true rather than a coincidence.

### The bundles are runnable. The scripts are what is missing.

From `task.toml` (all 480 identical in shape) and `environment/runtime/*`:

- Every task declares `docker_image = "apex-agents-env:0.2.0"` and carries no Dockerfile in
  its `environment/`. That combination is precisely what makes Harbor upload the task's own
  `environment/` into the container at start (`environments/definition.py`).
- `apex-entrypoint` only creates mount points. It explicitly does *not* fetch a world:
  "the world itself arrives after start, as Harbor's upload of the task's environment/
  directory".
- `apex-stage` runs as the task's `[environment.healthcheck]`, moves `/app/filesystem` and
  `/app/.apps_data` to `/filesystem` and `/.apps_data`, snapshots a read-only pristine
  baseline, and touches `/apex/ready`. Harbor polls the healthcheck before agent setup, so
  it is a real barrier, not a best effort.

So the world state travels *inside the bundle we already store*. The principal's summary —
one world-agent image with files imported at runtime — is right about the image; the import
is Harbor's upload of the bundle's own `environment/`, not a fetch of `world/`.

`apex-import` is a **second, alternative** path for deployments that cannot upload:
it `curl`s `worlds/<world_id>.zip` and `task_files/<task_id>.tar.gz` from `APEX_SOURCE_URL`,
which `serve-source.sh` serves locally and a GCS/S3 bucket serves in a batch run. No task in
this corpus declares it; it is the escape hatch, and it is the only consumer of `world/`.

What is therefore genuinely absent from what we store is small and real:

1. **`build.sh` bytes.** `_ingest_build_context` stores `environment/` and then records only
   whether the script *exists* (`has_script`), while its own component description claims
   "`environment/` + `build.sh`". The two `docker build -f … -t …` invocations, the two tags,
   and the `.dockerignore` the script writes before building are all unrecoverable from
   `environment/` alone. ~1.7 KB, and without it the 40 MB context is a pile of Dockerfiles
   with no documented entry point.
2. **`unpack-world.sh` and `serve-source.sh`.** The reconstruction path from the upstream
   mercor dataset, and the server the `apex-import` path requires.
3. **`world/` as addressable structure.** Not as bytes — those are stored — but as 33 named
   world trees and 141 task overlays. Without it nothing records which world a bundle's
   `environment/` came from, no one can serve the `apex-import` path, and the corpus cannot
   be regenerated.

### Scope added

- Store the complete package beside the 480 bundles: `environment/`, `world/`, and every
  regular file at the package root. Root files are discovered, not named, so a fourth script
  is picked up without an edit.
- `world/` goes through `put_dir_layered` (§12, D23). Report its **measured** newly-stored
  bytes rather than the predicted zero.
- Each part is one `RegistryComponent`, so a recipient can materialise the world without
  pulling the build context.

### Stated rather than hidden

- **All three parts are recorded under `ComponentKind.ENVIRONMENT_IMAGE`.** Honest for the
  build context and the scripts; a stretch for `world/`, which produces bundles rather than
  an image. The alternative is a new `DATASET_PACKAGE` kind, and `component_kind` is a
  Postgres enum defined by SPEC §8.4 — adding a value there is a spec change, not a ticket's
  call. Flagged as a follow-up; the rows are distinguished by `name` in the meantime.
- **`_pack_dir_into` normalises mode to 0644**, so the stored scripts lose their executable
  bit. That is archive format v2 doing its job — permissions must not move a digest — but a
  recipient runs `chmod +x`. Recorded in the component description rather than worked around.
- **The zip form is not preserved.** We store worlds as trees, the form `unpack-world.sh`
  produces and `apex-stage` consumes. `serve-source.sh`'s `worlds/<id>.zip` is re-creatable
  from a tree but not byte-identical to the upstream zip. `apex-import` only unzips, so this
  costs nothing at run time; it does mean we are not a bit-exact mirror of mercor's archive.
- **`world/` still gets no table and no entity.** D15 stands. It is stored content addressed
  by a manifest, exactly as a bundle is.

## Review

**Acceptance met, and the amendment's central prediction was measured rather than argued:
storing all 11.96 GB of `world/` cost zero bytes.**

### The run

```
ingesting dataset apex-agents/apex-agents: 480 of 480 tasks
  480/480  ingested=480 existing=0 failed=0 digests 24/24  11.3 GB  152s

dataset            apex-agents/apex-agents 1.0.0
manifest tasks     480
attempted          480
digests: sample-checked 24/480 (manifest trusted)
ingested           480
already indexed    0
failed             0
bytes stored       11.30 GB
elapsed            158.7s
harbor version     0.21.0
dataset row        810820b2-...  sha256:14564ee9e700da87e45429e22fed983ce7194257bf5a2c25c0767b27e8d87f9b

package parts (3):
  environment       10.3 MB    2614 files  (archived)
  world              0.0 MB    5896 files  (layered, new bytes)
  scripts            0.0 MB       3 files  (archived)

environment images (2):
  apex-agents-env:0.2.0     5.4 GB  local_image_id  sha256:6452ee7a...
  apex-agents-grader:0.2.0  1.1 GB  local_image_id  sha256:1ff21464...
```

### The index

```
 apex_rows | apex_distinct | apex_digests
-----------+---------------+--------------
       480 |           480 |          480

     provenance      | visibility | count
---------------------+------------+-------
 benchmark_reference | benchmark  |   480

 task_environment_images | 480
 apex-agents-env:0.2.0    | resolved t | local_image_id
 apex-agents-grader:0.2.0 | resolved t | local_image_id
```

R26 holds: 480 tasks, 480 rows, 480 distinct digests, 480 distinct `(org, name)`. R25 and 007's
trigger derived `visibility=benchmark` for all 480 at INSERT with no visibility code in this
change, as predicted.

The shared dev database `ge` is the one piece of state this ticket writes that everyone can
see. **Before: 294 task rows** (all `benchmark_reference`, the stale half-corpus), 1 registry
component, 1 dataset. **After: 480 apex rows**, 3 registry components, 1 dataset. The 294 were
truncated rather than updated, per R26.

Two further rows exist in `tasks` under org `ge` (`ge/gate-probe`) written by ticket 010's
agent during this run. They are not apex tasks and are not this ticket's; `select count(*)
from tasks` therefore reads 482 while the corpus reads 480. Worth stating rather than
quietly filtering, because a bare count is exactly the number someone will check later.

### Storage, measured three ways

| measurement | result |
|---|---|
| ticket 005, 480 bundles only | 11.32 GB from 169.5 GB logical, 15.0x |
| this run, `bytes stored` for the 480 bundles | 11.30 GB in 158.7s |
| **complete package**, unioning all 481 layer manifests | **11.33 GB from 181.47 GB logical, 16.0x** |

The complete package is 8,066 distinct blobs plus 20.4 MB of manifests. Adding `world/`,
`environment/`, and the scripts to a store that already holds the bundles costs **~10 MB**,
and all of it is the build context:

| part | files | logical | newly stored |
|---|---|---|---|
| `world/` | 5,896 (33 worlds, 141 overlays) | 11.96 GB | **0 bytes** |
| `environment/` | 2,614 | 10.30 MB | 10,295,289 B |
| scripts | 3 | 6,051 B | 2,550 B (archive) |

`world/` reporting exactly zero — not "small" — is the strongest available confirmation that
the audit's 11 GB was a `du` artifact and that layers key on content. It is a real 11.96 GB
of addressable structure obtained for the cost of a manifest.

**The ordering is the measurement.** `_ingest_package_sources` runs *after* the task loop, and
that is load-bearing rather than incidental: storing the world first would have it pay for
every byte the bundles then dedupe against. Identical total, but the report would attribute
shared content to `world/` instead of to the bundles that already carry it — the same
double-count, relocated into our own output. The build context still runs before the loop,
because `EnvironmentImage` rows point at it.

### The package round-trips

Rebuilt from the store and compared against the source:

```
world files: materialised=5896  source=5896  identical set=True
world bytes on disk after materialise: 11,959,817,823
byte-identical spot check: 5/5 OK
  build.sh            1724 B  identical=True
  serve-source.sh     2335 B  identical=True
  unpack-world.sh     1992 B  identical=True
environment files=2614  dockerfiles=['agent/Dockerfile', 'grader/Dockerfile']
runtime verbs=['apex-collect', 'apex-entrypoint', 'apex-import', 'apex-mcp', 'apex-stage']
```

### Resumable and idempotent, proven not assumed

- **Resumable.** `kill -9` at 30 seconds left 100 apex rows durable at the last `commit_every`
  boundary. The re-run reported `ingested=380 already indexed=100 failed=0` and finished at
  480 rows / 480 distinct digests — no duplicates, nothing re-packed.
- **Idempotent.** Two further full runs each reported `ingested=0 already indexed=480
  failed=0`, `bytes stored 0.00 GB`, in 12-13s against 158.7s cold. Row count before and
  after: 480 and 480. All three package part digests were byte-identical across every run.

### Found while running, outside this ticket's scope

- **The Harbor conformance guard did not guard.** `pytest.importorskip("harbor")` cannot
  detect the real Harbor's absence, because `harbor-rewardkit` contributes `harbor.cli` and
  `harbor.leaderboard` to the same namespace package — `import harbor` succeeds, the skip
  never fires, and the four conformance tests fail on `from harbor.publisher...` instead.
  Harbor is an optional extra (`ge-core[harbor]`) and CI runs `uv sync --all-packages`, which
  does not install it, so **these four tests fail on CI as written**. Verified rather than
  reasoned, on both halves: the local venv was already in exactly that state when the failure
  appeared (`site-packages/harbor` held only `cli` and `leaderboard`, `harbor.__file__` was
  `None`), and `uv sync --all-packages --dry-run` — the literal CI command — reports
  `Would uninstall ... harbor==0.21.0`. Guard changed to
  `importorskip("harbor.publisher.packager")` so absence skips as designed, and
  `harbor==0.21.0` reinstalled locally so they actually run: 28 passed in `test_bundles.py`.
  Whether CI should install the extra belongs to ticket 002's owner — a conformance proof
  that silently does not execute is worth strictly nothing, and skipping is only the honest
  failure mode, not a fix.
- **`ComponentKind` has no honest home for a world.** All three parts are recorded as
  `ENVIRONMENT_IMAGE`, which fits the build context and the scripts and does not fit `world/`.
  `component_kind` is a Postgres enum whose values SPEC §8.4 defines, so adding
  `DATASET_PACKAGE` is a spec change rather than a ticket's call. Rows are distinguished by
  `name` in the meantime.
- **The executable bit does not survive.** Archive format v2 normalises mode to 0644 by
  design, so materialised scripts need `chmod +x`. Recorded in the component description
  rather than special-cased — permissions must not be able to move a digest.

### Deferred, stated rather than hidden

- **The legacy blobs are still there.** `.ge-data/blobs` reads 82 GB, of which ~71 GB is the
  per-task tarballs from the pre-005 runs; the live package is 11.33 GB. 005 deferred the
  deletion and it is deferred again here for the same reason plus one more: other agents are
  working in this tree, and a 71 GB delete keyed on a manifest union is not something to run
  beside them. The union computed above is exactly the reachability set a sweep would need.
- **Zip fidelity.** Worlds are stored as trees, the form `unpack-world.sh` produces and
  `apex-stage` consumes. `serve-source.sh`'s `worlds/<id>.zip` is re-creatable but not
  byte-identical to mercor's upstream archive. `apex-import` only unzips, so nothing at run
  time depends on it.
- **Neither image is portable.** Both name no registry, so their bytes exist only on this
  machine and both digests are `local_image_id`. The build context and `build.sh` are now
  what make them reproducible, which is precisely why the scripts had to stop being a
  boolean. Pushing them is ticket 017/018 territory.
