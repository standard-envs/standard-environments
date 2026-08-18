---
id: 018
title: Build a task's agent image on demand from its MCP selection
spec: "D16, §5.3e, §5.3f, §8.4 (authoring)"
depends_on: [012, 017]
estimate: L
---

## Context
The authoring flow in §8.4 lets a contributor pick MCP servers from a selector or point at a
GitHub repo. Nothing turns that selection into a runnable container. Today the only path to
an agent image is the one apex took: a human wrote a Dockerfile and a `build.sh`, baked
eleven MCP servers in, and shipped 20.6 GB.

That does not survive contact with the product. A contributor who picks three MCPs should not
wait on a hand-written Dockerfile, and we should not accumulate one bespoke 20 GB image per
author. The build has to be a function of the selection.

The constraint that makes this tractable is D16: whatever we build must implement the same
five verbs, so a composed image is substitutable for `apex-agents-env` everywhere downstream
and `task.toml` generation does not branch on which image it got.

## Scope
In:
- **Build spec as data.** A task's image requirement is a normalized record — base image,
  ordered list of MCP components (each pinned to a registry component version or a git SHA),
  and any declared system packages. Category B, no jsonb blob. This is what the selector
  writes and what the builder reads.
- **Content-addressed build.** Digest the canonical serialization of the build spec; that
  digest is the image tag. Two contributors selecting the same three MCPs get the same
  image and the second build is a cache hit, not a rebuild. Without this, image count grows
  with task count and storage repeats the 005 mistake one layer up.
- **Layer ordering for cache reuse.** Base and system packages first, MCP servers last and
  each in its own layer, so adding a fourth MCP to a selection rebuilds one layer.
- **The five verbs come from the base**, not from each MCP: `entrypoint`, `stage`, `collect`,
  `import` ship in the `ge-minimal` base (012); composition only adds `mcp <name>` handlers.
  This is what keeps the contract from being re-implemented per selection.
- Run 012's contract checker on every composed image before it is usable, and record the
  result. A composed image that fails certification is a build failure, not a task failure.
- Record the image with `image_origin = 'composed'` (017) and pin its resolved digest.

Not in:
- The MCP selector UI, and the security review that gates a GitHub-sourced MCP into the
  public catalog (§5.4). This ticket assumes a selection has already been made and approved.
- Remote/registry push. Local daemon builds only; `registry_host` stays NULL and 017's
  portability signal correctly reports "not yet portable".

## Acceptance
```
uv run python -m ge_api.cli image compose --spec <fixture.toml>
```
builds an image, certifies it against the five verbs, and prints the build-spec digest and
the resolved image digest.

Running it twice on the same spec is a cache hit: the second run does not invoke `docker
build` and returns the same image digest. Changing one MCP version changes the build-spec
digest and produces a different image.

```
uv run pytest services/api/tests/test_image_compose.py -q
```
passes, including: identical specs in different field order produce the same digest
(canonical serialization); a spec naming an unknown MCP fails before any build starts; a
composed image failing contract certification is not recorded as usable.

An end-to-end check: a task authored against a two-MCP composed image runs through
`harbor run` and grades, using the same code path as an apex task.

## Notes
- Apex's `build.sh` and `environment/mcps/` are the reference for what a working MCP layout
  looks like: `/Users/djb/Projects/datasets/data/harbor/apex-agents/environment/`.
- Watch the base-image size. `ge-minimal` plus three MCPs should be small; if a composed
  image approaches apex's 20 GB, the base has absorbed something that belongs in a layer.
- The build-spec digest is the same idea as the bundle digest and should reuse its
  canonicalization discipline, not invent a second one.

## Review

Implemented. `make check` green (see Evidence). Docker suite: `make test-docker` →
**8 passed, 746 deselected** (3 from 012, 5 new here).

### The build-spec schema

A selection is a normalized record, digested, and the digest is the tag.

**Input** — TOML, what the selector writes
(`services/api/tests/data/image_specs/two-mcp.toml`):

```toml
base = "ge-minimal:0.1.0"
system_packages = []

[[mcp]]
name = "clock"
version = "0.1.0"

[[mcp]]
name = "notes"
version = "0.1.0"
```

A GitHub-sourced server (R4's second path, R28's protocol) is the same array with
`repo` + `commit` + optional `subdir` instead of a catalog name. The commit must be a
full 40-hex SHA: a branch is not a pin, and a spec digest over an unpinned source is a
cache key that lies.

**Component descriptor** — `component.toml`, *inside* the component, so a cloned repo
carries its own build recipe at the pinned commit rather than needing a parallel record
on our side:

```toml
name = "clock"
version = "0.1.0"
run = "python3 -u server.py"     # rendered into /opt/ge/mcp/clock/run
roots = ["/.ge_state/clock"]     # unioned by ge-roots; what stage and collect cover
system_packages = []             # apt, unioned into one pre-MCP layer
install = []                     # extra RUN lines inside this MCP's own layer
[env]                            # rendered into /opt/ge/mcp/clock/env
CLOCK_STATE_ROOT = "/.ge_state/clock"
```

`run`, `env`, and `roots` are **generated into the image**, never shipped by the
component. That one decision is what lets a vendored catalog component and a cloned
GitHub repository agree on nothing but `component.toml` — a repo written for `uvx` has no
reason to carry a file laid out for our dispatcher.

**Digest preimage** — canonical JSON (keys sorted at every level, `(",",":")`, UTF-8, no
floats), sha256, rendered `sha256:<hex>`:

```json
{"base":{"digest":"sha256:e57c…","reference":"ge-minimal:0.1.0"},
 "mcps":[{"name":"clock","source":{"content_digest":"sha256:f49f…","kind":"catalog"},"version":"0.1.0"},
         {"name":"notes","source":{"content_digest":"sha256:b023…","kind":"catalog"},"version":"0.1.0"}],
 "schema":"ge.image-build-spec/1",
 "system_packages":[]}
```

Four choices in there are load-bearing:

- **The MCP list is sorted by name and packages are a sorted set.** A selection is a
  *set*; keying the cache on click order would build identical images twice.
- **Per MCP the preimage carries the pin, never the resolved descriptor.** A content
  digest for a catalog component, `repo`+`commit`+`subdir` for a git one. Both determine
  the content completely and neither requires fetching, which is what lets a cache lookup
  answer without a clone.
- **`path` is deliberately absent** from a catalog source's preimage. It is where the
  component was read on one machine; the digest beside it says what was read. Hashing it
  would key the cache on the checkout location, so `/Users/a/repo` and `/srv/build/repo`
  would build the same bytes twice. Kept on the row as provenance, which is a different
  job. `test_the_digest_does_not_depend_on_where_the_catalog_lives` pins it.
- **The base is pinned by resolved digest**, so rebuilding `ge-minimal` invalidates every
  composed image. Correct and expensive; the alternative is §5.3e's mutable-tag failure
  one layer up.

**Schema** — two tables, migration `018a1b2c3d4e` (`down_revision` rebased to
`013a1b2c3d4e` by the integrator; one head):

```
image_build_specs
  spec_digest      text UNIQUE NOT NULL     -- identity and cache key
  schema_version   text NOT NULL            -- which serialization produced it
  base_reference / base_digest / tag
  system_packages  text[] NOT NULL          -- ordered opaque list, read back whole
  status           image_build_status NOT NULL   (pending | built | failed)
  built_image_id   -> environment_images ON DELETE SET NULL
  build_error, author_id, published_at, review_state
  is_shareable     bool GENERATED ALWAYS AS (published_at IS NOT NULL
                        AND review_state = 'approved') STORED
  CHECK status <> 'built' OR built_image_id IS NOT NULL
  CHECK published_at IS NULL OR status = 'built'

image_build_spec_mcps  (spec_id, name) PK, UNIQUE (spec_id, position)
  position, version, source_kind (catalog | git)
  source_path, content_digest | source_repo, source_commit, source_subdir
  CHECK (catalog AND path AND digest) OR (git AND repo AND commit)
```

`system_packages` is an array and the selection is a child table, following the rule at
the top of `db/tables/catalog.py`: an ordered opaque scalar list rendered into a
Dockerfile is an array; a value queried from the other direction is a table. *Which
composed images pin this component at this commit* is what a CVE in a contributor's MCP
turns into, and it is a `WHERE`.

### R32, and why it is a generated column

R32 says a composed image is private until the author publishes it **and** the
submission clears security review — both, never either. The review is P3 and undesigned
and nothing here implements it. What is implemented is that publication alone cannot make
an image shareable, and it is a **stored generated column** rather than a boolean an
application path sets. Principal intuition 5 exactly: build the switch, not the
migration. Nothing can flip `is_shareable` without satisfying both halves — not a
backfill, not a `psql` session, not a writer who never read this file.

```
$ psql -U ge -d ge -c "select substring(spec_digest from 1 for 23) as spec_digest, tag, status, is_shareable, review_state, published_at from image_build_specs order by created_at"
       spec_digest       |                     tag                      | status | is_shareable | review_state | published_at
-------------------------+----------------------------------------------+--------+--------------+--------------+--------------
 sha256:764f0c219681a035 | ge-composed:764f0c219681a035bfcbb7e7d2e27fa7 | built  | f            | task_scoped  |
 sha256:b568fd2023c59c84 | ge-composed:b568fd2023c59c84be74b67f5c7db330 | failed | f            | task_scoped  |
(2 rows)
```

### Acceptance, verbatim

**1. `image compose` builds, certifies, and prints both digests.**

```
$ uv run python -m ge_api.cli image compose --spec services/api/tests/data/image_specs/two-mcp.toml --no-record

build spec digest  sha256:764f0c219681a035bfcbb7e7d2e27fa7bc55c7bc0c19202112177c0aacce9f14
image              ge-composed:764f0c219681a035bfcbb7e7d2e27fa7
base               ge-minimal:0.1.0  sha256:e57c2a9b4ee2c0227595ac8aabdd3d43aceae9d2bc2485a0bbe1c0d6f33d91c3
mcp servers        clock, notes
system packages    (none)
cache              miss (built)
image digest       sha256:a350628768cec4997d2aa7a3af4418ec1467fd4f64e55ea7195eae8188698706  0.05 GB

image              ge-composed:764f0c219681a035bfcbb7e7d2e27fa7
contract version   1
verb paths from    manifest
advertises         clock, echo, notes

entrypoint: ok (/usr/local/bin/ge-entrypoint)
    exec'd /bin/true and exited 0
stage:      ok (/usr/local/bin/ge-stage)
    stage_barrier: exits 1 while the upload is incomplete; stage_release: exits 0 once the world is staged
mcp:        ok (/usr/local/bin/ge-mcp)
    mcp_dispatch: rejects an unknown server name (exit 2); clock: completed an initialize handshake over stdio; echo: completed an initialize handshake over stdio; notes: completed an initialize handshake over stdio
collect:    ok (/usr/local/bin/ge-collect)
    collect_artifact: one archive, 18 members, 459 bytes; collect_reporting: exits 1 when it cannot write the declared path
import:     ok (/usr/local/bin/ge-import)
    present; refuses to run without its input (exit 1). ...

contract_ok        true

status             built

build log (tail):
  #5 [1/6] FROM docker.io/library/ge-minimal:0.1.0@sha256:e57c2a9b…
  #6 [2/6] COPY mcp/clock/ /opt/ge/mcp/clock/
  #7 [3/6] RUN chmod 0755 /opt/ge/mcp/clock/run
  #8 [4/6] COPY mcp/notes/ /opt/ge/mcp/notes/
  #9 [5/6] RUN chmod 0755 /opt/ge/mcp/notes/run
  #10 [6/6] COPY ge-contract.json /etc/ge-contract.json
  #11 naming to docker.io/library/ge-composed:764f0c219681a035bfcbb7e7d2e27fa7 done

selection:
  clock            0.1.0      catalog/mcp/clock sha256:f49ff9e976f51f23063416db6d434ab6f2f658aefca46fd148b1ab06ecb59eb3
  notes            0.1.0      catalog/mcp/notes sha256:b02381a95b54556e0b6df47d6b1c88e7bae4220e8209d0ca3e8ceaf252ceb05d

elapsed            1.1s
EXIT=0
```

The `mcp` line is the composition working: three real `initialize` handshakes, two from
layers this build added and `echo` from the base — "composition only adds handlers",
observed rather than asserted.

**2. The same spec twice is a cache hit.** Immediately re-run, no arguments changed:

```
$ uv run python -m ge_api.cli image compose --spec services/api/tests/data/image_specs/two-mcp.toml --no-record
21:31:44 INFO    cache hit for ge-composed:764f0c219681a035bfcbb7e7d2e27fa7 (sha256:764f0c219681a035bfcbb7e7d2e27fa7bc55c7bc0c19202112177c0aacce9f14)

build spec digest  sha256:764f0c219681a035bfcbb7e7d2e27fa7bc55c7bc0c19202112177c0aacce9f14
image              ge-composed:764f0c219681a035bfcbb7e7d2e27fa7
cache              HIT (no docker build)
image digest       sha256:a350628768cec4997d2aa7a3af4418ec1467fd4f64e55ea7195eae8188698706  0.05 GB
...
contract_ok        true
status             built
elapsed            0.4s
EXIT=0
```

Same build-spec digest, **same resolved image digest**, and the run emits no build log at
all — there is nothing to print, because `docker build` was never invoked. 1.1s → 0.4s.

**The cache authority is the daemon, not the database.** `compose` has to work without a
live Postgres (the acceptance runs it against a spec file and nothing else), and a cache
whose authority is a row would report a hit for an image somebody has since pruned.

**3. Changing one MCP version produces a different image.** Same two servers, `clock`
bumped 0.1.0 → 0.2.0:

```
$ uv run python -m ge_api.cli image compose --spec /tmp/two-mcp-v2.toml --catalog /tmp/cat2 --no-record
build spec digest  sha256:8a0563c81a50636fa9da96a2002c2649a7348f858cf6fd87f942eb21f97dc956
image              ge-composed:8a0563c81a50636fa9da96a2002c2649
cache              miss (built)
image digest       sha256:3d6f1dd69ed4ee473813b559523d668d16f65782e3103a0bf8e7e19f6103f3cc  0.05 GB
```

**4. `pytest services/api/tests/test_image_compose.py -q`** → **41 passed, 5 deselected**
(the 5 are the `docker` ones, run separately). Including all three named criteria:
`test_the_same_selection_written_two_ways_has_one_digest`,
`test_an_unknown_mcp_fails_and_names_what_is_available`, and
`test_a_composition_that_fails_certification_is_not_usable`.

An unknown MCP, for real, with nothing built:

```
$ uv run python -m ge_api.cli image compose --spec services/api/tests/data/image_specs/unknown-mcp.toml
error: 1 of 2 selected MCP server(s) could not be resolved, so nothing was built:
  - unknown MCP 'definitely-not-published': nothing at catalog/mcp/definitely-not-published. Available: clock, notes.
EXIT=2
```

Resolution has no side effects at all — it reads files, validates, and returns a value —
which is how that criterion stays true as the module grows.

**5. End to end: a task authored against a two-MCP composed image runs through
`harbor run` and grades.** The harvest (D6) expected this to be unachievable under
`depends_on: [012, 017]` and recommended downgrading it. It was achievable; 011 landed and
Harbor 0.21.0 is installed, so it was done in full rather than downgraded. Bundle vendored
at `cli/example/composed-two-mcp/`.

```
$ uv run ge run --task cli/example/composed-two-mcp --agent oracle
  1.0000  reward
```

Per criterion:

```
$ cat runs/2026-08-17__21-37-11/composed-two-mcp__*/verifier/reward-details.json
 file_contains:app/answer.md              1.0
 file_exists:filesystem/brief.md          1.0
 file_exists:.ge_state/clock/reads.log    1.0
 file_exists:.ge_state/notes/notes.txt    1.0
```

Same code path as an apex task: a pre-built image named by `docker_image`, `environment/`
uploaded as the world, a `ge-stage` healthcheck barrier, a `[[verifier.collect]]` hook,
and a separate verifier grading the copied artifact. The collected archive is the whole
finding:

```
$ tar tzf .../artifacts/tmp/ge_final.tar.gz
app/answer.md
.ge_state/clock/reads.log
.ge_state/echo/
.ge_state/notes/notes.txt
filesystem/brief.md
var/lib/ge/pristine/...
```

**Three state roots in one snapshot, none of them named anywhere in `ge-collect`.**
`ge-roots` unioned them from the two layers this build added plus the base's own. That is
the composition property, and it is exactly what apex cannot do: `apex-collect` hardcodes
`tar czf ... filesystem .apps_data app/answer.md`, so the same task there would have
graded against a snapshot missing both servers' data — and graded it a *pass*, because
nothing checks.

### Composed image size vs apex

| | `docker image inspect .Size` |
|---|---|
| `ge-minimal:0.1.0` (base) | 45 MB |
| `ge-composed:764f…` (base + clock + notes) | **45 MB** (+43 KB) |
| `apex-agents-env:0.2.0` | **5,422,973,790 (5.42 GB)** |

**120× smaller, and the two components cost 43 KB.** `test_a_composed_image_stays_close_to_its_base`
asserts the overhead is under 5 MB.

**The ticket's size tripwire is written against the wrong baseline and is amended here.**
It says "if a composed image approaches apex's 20 GB, the base has absorbed something that
belongs in a layer". Two things are wrong with that. The number is not the one the
database stores — `docker image inspect .Size` reads 5.42 GB for apex, not 20 GB (that is
`docker system` disk usage, which counts uncompressed layer storage). And the diagnosis is
backwards: the harvest measured apex's bulk as **8.9 GB across eleven virtualenvs**, most
of it the same dev tooling duplicated per server by `uv sync --all-extras`, against a
109 MB debian base and a 1.88 GB apt layer. Size is an MCP-layer problem, not a base
problem. So the check that landed is against **the base**, which is the number that
actually catches the failure: two components adding a few kilobytes of Python must add a
few kilobytes of image.

### Blocking questions from `questions/images.md`, answered

- **Q1 (the "five verbs come from the base" bullet is not achievable on apex's design).**
  Took **A**, drop-in dispatch — and it cost nothing, because 012 shipped exactly that
  layout in `ge-minimal`: `ge-mcp <name>` exec's `/opt/ge/mcp/<name>/run`, and `ge-roots`
  unions `/etc/ge-roots` with every installed server's `roots` file. `ge-stage` and
  `ge-collect` are selection-independent **by construction**, which the E2E archive above
  demonstrates rather than asserts. **The ticket's bullet is amended**: composition adds
  `mcp <name>` handlers *and* the state roots they own, and it is the base's `ge-roots`
  that makes the second half free.
- **Q2 (MCPs have no source today).** Took **A for the fixtures and C as the production
  path, one descriptor format serving both**, as recommended. `catalog/mcp/{clock,notes}`
  are real, small, vendored MCP servers — real because certification probes every
  advertised server with a genuine `initialize` handshake, so a stub would make the whole
  check ceremonial. `fetch_git_component()` implements the R28 path (blobless partial
  clone, fetch by SHA, detached checkout) against the same `component.toml`. **Deferred:
  the git path has no test against a real remote** — see Deferred.
- **Q3 (what is in the descriptor, and where does it live).** Inside the component, not in
  a table. `RegistryComponent`'s own docstring argues the principle ("kind-specific content
  is content-addressed in object storage and referenced by digest"), and the harvest
  recommended the descriptor file; the only change is that the catalog is a *directory* of
  component trees rather than object storage, because no registry row has ever been
  published and a directory is reviewable in a pull request. `catalog/mcp/README.md` says
  so.
- **Q4 (which canonical serialization).** Took **A**, RFC 8785-shaped JSON, with the exact
  preimage written down above and in the module docstring. **The ticket's note that this
  should "reuse the bundle digest's canonicalization discipline" needed the harvest's
  correction (D5):** `harbor_content_digest` is a file-tree manifest hash, not a record
  canonicalizer, so there was nothing to reuse for a *record*. What is reused is the rule —
  sort, delimit unambiguously, hash, render `sha256:` — and `directory_digest()` is the
  file-tree half, written to the same `relpath\0…\n` shape so a component's content pin and
  a bundle's content pin mean the same kind of thing. It adds the executable bit, because a
  tree differing only in whether `run` is executable produces an image that either works or
  does not.
- **Q5 (base pinned by tag or digest).** **By digest**, as recommended, with the tag stored
  beside it for legibility and the *resolved image digest* recorded separately — which is
  what makes the two-run cache-hit test meaningful. A spec may also pin `base_digest`
  explicitly, and a tag that has moved under it is a hard error rather than a rebuild.
  System packages float; see Deferred.
- **Q6 (where the cache lives; does a composed image leave the host).** **Took A, not the
  harvest's recommended B**, and this is the one place the recommendation was declined.
  The ticket's Not-in list is explicit: "Remote/registry push. Local daemon builds only;
  `registry_host` stays NULL and 017's portability signal correctly reports *not yet
  portable*." Standing a `localhost:5000` registry up would have been widening the ticket's
  own stated scope. The consequence is real and is stated in the module docstring and in
  SPEC §8.4c: a composed image runs on the machine that built it and nowhere else, and
  §8.7's GKE substrate needs a registry. Deferred with a due date, not a design.
- **Q7 (when is a composed image built).** R29 settled it while the harvest was open: **at
  submission**, with an explicit build action available while authoring. `compose_image()`
  is that action and takes no session; `record_composition()` is the separable second step.
  A missing image at run time is rebuildable from the stored spec, which is the entire
  point of storing it.

### Ticket defects, dispositions

- **D1 ("the five verbs come from the base" is factually wrong for `stage` and `collect`).**
  Correct about apex and no longer true of our base. Amended; see Q1. The failure it warns
  about — add an MCP with a new state root, leave `collect` alone, grade against a snapshot
  missing that data — is what the E2E's `.ge_state/*` criteria exist to catch.
- **D2 (`apex-mcp` cannot be the model for per-layer addition).** Agreed, and it is not the
  model. `ge-minimal`'s dispatcher is.
- **D3 (the 20 GB tripwire is a wrong diagnostic).** Agreed and amended; see the size table.
- **D4 (the CLI does not exist).** 012 created `image` as a *group* precisely so this ticket
  could extend rather than create. `image compose` sits beside `image check`; nothing was
  renamed.
- **D5 (the canonicalization note points at something that does not apply).** Agreed; see
  Q4.
- **D6 (the E2E is not achievable under the stated dependencies).** It was achievable and
  was done in full — reward 1.0 against real criteria, not "harbor run reached the agent".
- **D7 (local-only builds are unrunnable under §8.7).** True, and accepted per the ticket's
  own scope. See Q6.
- **D8 (size accounting mismatch).** Confirmed. Nothing here quotes 20 GB; the comparison is
  against `docker image inspect .Size`, which is what `images.py` stores.
- **D9 (the base shipping `import` ships a verb nobody calls).** 012's call, unchanged here:
  recorded present-and-refusing, never fatal.

### Assumptions from the harvest that were resolved differently

- **"A certification failure ... deletes the built image."** It does not, and deleting it
  would have been wrong. 012 made a failed check *recordable*; this ticket keeps the image
  and marks the **spec** unusable. Both invariants hold at once: the `environment_images`
  row exists with `contract_ok = false` and its per-verb detail, and
  `image_build_specs.status = 'failed'`. A reviewer handed a status and no image cannot act
  on it. `test_a_composition_that_fails_certification_is_not_usable` pins both halves.
- **"System packages are declared per-MCP and installed in that MCP's own layer."** Not
  taken. They are unioned, sorted, and installed in **one layer before any MCP layer**, and
  the trade is stated rather than hidden: adding a server that declares no new package
  rebuilds exactly one layer (the ticket's cache bullet, literally true), and adding one
  that declares a new package invalidates the apt layer and everything after it. Per-MCP apt
  layers would preserve reuse in the second case at the cost of an `apt-get update` per
  selected server. `test_the_dockerfile_orders_layers_for_cache_reuse` and
  `test_adding_a_server_reuses_the_layers_below_it` pin the ordering and the reuse.
- **"`--spec <fixture.toml>` works with no DB round-trip."** Held. `--no-record` is the
  acceptance path and needs no Postgres.

### Findings beyond the ticket

**1. `harbor task init` scaffolds the exact trap the harvest measured.** It writes
`environment/Dockerfile`, and `should_upload_environment_dir()` returns False the moment
that file exists — so a task scaffolded by the stock template and then pointed at a
pre-built image silently uploads no world. The agent starts against an empty
`/filesystem`, `ge-stage` releases (nothing to stage), `ge-collect` produces a valid
archive of nothing, and the task grades empty with no error anywhere. The E2E task deletes
that file and puts the world in `environment/filesystem/` instead. **Worth a `ge task
validate` check:** a task naming `docker_image` while carrying `environment/Dockerfile` is
always a defect, and it is a two-line check. Not done here — `cli/` is not this ticket's
file.

**2. Harbor re-materializes a declared artifact at its original *source* path inside the
verifier, not in the workspace.** `artifact_handler.upload_artifacts`: "Every entry is
uploaded to its original `source` path". `/tmp/ge_final.tar.gz` lands at
`/tmp/ge_final.tar.gz`, not at `/app/ge_final.tar.gz` and not at `/app/tmp/…` (which is
where it sits on the *host*, under `artifacts/`). Two runs of the E2E task were burned on
that before reading the source. It is worth stating anywhere we document the separate
verifier, because the host layout and the container layout differ and the obvious guess is
the host one.

**3. `ge-minimal:0.1.0` was not on this machine and had to be rebuilt**, and it came back
with a different digest than the one 012 recorded — `sha256:e57c2a9b…` here. Nothing is
wrong; the image was pruned and rebuilt from an unchanged context. It is a live instance of
the property Q5 is about: the base digest is inside every composed spec digest, so a base
rebuild moves every composed tag. If that turns out to be too expensive in practice, the fix
is a reproducible base build, not a looser pin.

### Deferred, with reasons

- **No registry push, so composed images are host-local.** The ticket excludes it; §8.7
  needs it. See Q6. `registry_host` is NULL on both composed rows, which is 017's
  portability signal telling the truth.
- **The git-sourced MCP path is implemented but has no test against a real remote.**
  `fetch_git_component()` is exercised only through `parse_git_entry`'s validation. A real
  test needs either network in CI or a fixture bare repo; the second is the right answer and
  is a small follow-up. R28's own expectation — "expect trial and error to get a given repo
  building" — means the failure message carries git's stderr verbatim rather than a summary.
- **System package versions float.** `apt-get install jq` inside a layer is not
  bit-reproducible over time even at a fixed spec digest. Pinning would need a snapshot
  mirror and is a much larger ticket; stated here rather than discovered later. Neither
  vendored component declares any package, so nothing today depends on it.
- **Nothing enforces that a task's image was actually composed from its recorded spec.**
  Like 012's certification and 017's origin, this records and does not refuse. `status` and
  `is_shareable` are the facts a future gate reads.
- **`image compose` has no `--publish`.** Publishing is an author action in a UI that does
  not exist, and adding a CLI flag that flips half of R32 would be building the switch
  before the thing it switches. `published_at` and `review_state` are writable; nothing
  writes them yet.
- **The E2E bundle's `docker_image` is a content address and will go stale.** Rebuild
  `ge-minimal` or edit a component and the tag moves. `cli/example/composed-two-mcp/README.md`
  says so and gives the regeneration command. Automating it would mean the example task
  rewriting its own `task.toml`, which is worse than a documented step.
- **SPEC §5.3f is still not amended** (012 deferred `import`'s wrong table row and the
  manifest to the integrator). §8.4c is amended here, which is this ticket's `spec:` field.

### Evidence

```
$ export GE_API_TEST_DATABASE_URL=postgresql+asyncpg://ge:ge@localhost:5432/ge_test_018
$ make check
uv run ruff check .
All checks passed!
uv run ruff format --check .
238 files already formatted
uv run pytest packages services cli -q -m "not docker"
746 passed, 8 deselected, 2 warnings in 23.76s
cd web && pnpm type-check && pnpm lint
cd web && pnpm test
 Test Files  9 passed (9)
      Tests  148 passed (148)

$ make test-docker
8 passed, 746 deselected

$ cd services/api && uv run alembic heads
018a1b2c3d4e (head)
```

Both warnings are `alembic` reporting that a stored generated column's default cannot be
modified — one for `image_build_specs.is_shareable` (this ticket) and one for
`validity_gate_results.passed` (010, pre-existing). They are `test_schema_matches_models`
comparing a computed column, not a schema mismatch.

A per-agent test database was used throughout (repo rule 10, R31 amended). Nothing in this
ticket ran against the shared `ge_test`.
