# Harvest — environment images cluster (012, 018)

Scope: tickets **012** (five-verb contract certification) and **018** (composed image builder).
017 read for context only, not harvested.

Everything below was verified against the real apex image (`apex-agents-env:0.2.0`, present
locally), the real runtime scripts, a real `task.toml`, Harbor 0.21.0's installed source, and
the repo's current schema/CLI. Commands and their output are quoted where the conclusion turns
on them.

---

## Evidence gathered (shared by both tickets)

**Verb probe, run inside the real image:**

```
$ docker run --rm --entrypoint /bin/bash apex-agents-env:0.2.0 -c '...'
apex-entrypoint: /usr/local/bin/apex-entrypoint
apex-stage:      /usr/local/bin/apex-stage
apex-mcp:        /usr/local/bin/apex-mcp
apex-collect:    /usr/local/bin/apex-collect
apex-import:     /usr/local/bin/apex-import
--- stage (no upload) ---            stage exit=1
--- collect on empty ---             collected 4.0K to /tmp/t.tgz   collect exit=0
    tar tzf → filesystem/ .apps_data/ app/answer.md
--- mcp bogus ---                    apex-mcp: unknown server 'nosuch'   exit=2
--- import, no env ---               APEX_SOURCE_URL is required        exit=1
--- collect, unwritable path ---     "collected  to /nonexistent/dir/x.tgz"  exit=0, NO FILE
```

**Size accounting, measured not quoted:**

| what | bytes |
|---|---|
| `docker image inspect .Size` (the value `images.py` writes to `size_bytes`) | **5,422,973,790 (5.42 GB)** |
| `docker system` DISK USAGE | 20.8 GB |
| `/app/mcp_servers` (11 venvs) inside the image | **8.9 GB** |
| apt layer (build-essential, chromium, LibreOffice, python3.13, node) | 1.88 GB |
| npm `claude-code` + `codex` | 1.23 GB |
| `debian:trixie-slim` base | 109 MB |

Per-venv: code 1.7 G · pdfs 957 M · filesystem 897 M · calendar 879 M · mail 875 M ·
presentations 704 M · documents 699 M · spreadsheets 698 M · chat 660 M · fmp 609 M ·
edgar_sec 403 M. Inside one venv (pdfs): `_polars_runtime_32` 194 M, `nodejs_wheel` 200 M,
`basedpyright` 70 M, `litellm` 61 M, pandas 44 M, numpy 26 M + 29 M — largely dev tooling
dragged in by `uv sync --all-extras`, duplicated across all eleven venvs.

**Harbor 0.21.0 has no image-composition support.** `harbor --version` → `0.21.0`.
`harbor/environments/` provides providers (docker, gke, modal, …) and
`docker/docker-compose-build.yaml` builds from `environment/Dockerfile`. There is no MCP
selection, no layer composition, no build-spec concept. `MCPServerConfig`
(`harbor/models/task/config.py`) carries only `name`, `transport`, `url`, `command`, `args`
— confirming the `mcp <name>` shim's reason to exist. **Nothing to reuse; we build our own.**

**And we must build it out of band, not as a per-task Dockerfile.** Verified in
`harbor/environments/definition.py:39` — `should_upload_environment_dir()` returns `False`
the moment `environment/Dockerfile` exists. Letting Harbor build a composed image per task
would disable the world upload that `stage` exists to consume. The image has to be pre-built
and named by `docker_image`. That validates 018's shape and is worth stating in the ticket.

---

## 012 — Certify a base image against the five-verb contract

### 1. Blocking questions (6)

**Q1. There is no fixed name for any verb, so "the executables exist on `PATH`" is
unimplementable as written.** SPEC §5.3f says the verbs are "renamed `ge-*` for ours; apex
keeps its prefix." The only real image ships `apex-*`, and every `task.toml` names them by
absolute path (`command = "/usr/local/bin/apex-collect"`).

- **A. Mandate fixed names** (`/usr/local/bin/ge-{entrypoint,stage,mcp,collect,import}`).
  Then `apex-agents-env:0.2.0` fails certification until it is rebuilt — an *imported* image
  we specifically said (017) we cannot rebuild.
- **B. Image-declared manifest.** The image ships `/etc/ge-contract.json`:
  `contract_version`, absolute path per verb, and the list of advertised MCP names. The
  checker reads it. Apex gets one via a 1 KB derived tag (`FROM apex-agents-env:0.2.0` +
  `COPY`), never a rebuild.
- **C. Checker takes paths as flags / DB columns.**

**Recommendation: B.** It is the only option that makes §5.3f consequence 2 ("the workbench
generates `task.toml` from the contract") implementable — something has to tell the generator
which absolute path to write. Fix the manifest schema *in this ticket*; 018 depends on it.
Flag to 017's owner: the derived apex tag's `image_origin` is genuinely ambiguous
(imported bytes, platform-built layer).

**Q2. No MCP advertisement interface exists.** 012's scope says check `mcp <name>` "for each
name the image advertises." Verified: `apex-mcp` is a bash `case` statement with no list mode
(`apex-mcp --list` → `unknown server '--list'`, exit 2). Options: add `mcp --list` as a sixth
required verb (fails apex as-built, same problem as Q1-A); put the name list in Q1's manifest;
or pass names in externally from `task.toml`/the DB. **Recommendation: the manifest** — falls
out of Q1 for free.

**Q3. What counts as "starts a server over stdio"?** (a) process survives N seconds and does
not exit non-zero; (b) a real MCP `initialize` JSON-RPC exchange with a valid `serverInfo`
reply; (c) `initialize` + `tools/list`. **Recommendation: (b) as the floor** — (a) passes a
server that starts then deadlocks, which is exactly the flaky-race class §5.3f wants caught.
Sub-question that must be answered with it: several apex servers read a staged world
(`APP_FS_ROOT=/filesystem`, `STATE_LOCATION=/.apps_data/...`). **Does the checker stage a
synthetic world before probing, or are servers required to start against empty roots?** If
they are not, certification of apex will fail for reasons that have nothing to do with the
contract. This is the question I would most want answered before anyone writes code.

**Q4. Where does the check execute?** One `docker run` per verb (5–12 container starts against
a 20 GB image), or a single container running one self-contained probe script. And is a
`--skip-mcp` fast path needed so CI can run without pulling multi-GB images?
**Recommendation:** one `docker run`, one POSIX-sh probe piped over stdin, per-server timeout
configurable, `contract_ok = true` recorded only from a full (non-skipped) run.

**Q5. `stage`'s barrier semantics when there is nothing to stage.** Verified: `apex-stage`
exits 1 *forever* when `$STAGE/filesystem` and `$STAGE/.apps_data` are both absent, and
Harbor's `should_upload_environment_dir()` uploads nothing when `environment/` is empty. So a
`ge-minimal` task with no world data hits 120 failed healthchecks and dies.

- **A.** `stage` exits 0 when there is nothing to stage — loses the barrier property the
  checker is meant to assert.
- **B.** `stage` gated on an explicit signal (`GE_STAGE_EXPECT=1`, written into `task.toml`
  when `environment/` is non-empty). Barrier stays real and testable.
- **C.** Barrier becomes a separate verb.

**Recommendation: B.** Without a decision here, "stage exits non-zero until staging completes"
is not a testable criterion on `ge-minimal`, and the ticket's own "degrades cleanly" goal
fails on its first image.

**Q6. `contract_ok` semantics with an optional verb, and who owns `contract_version`.** Is
`contract_ok = true` legal with `import: missing`? What is `contract_version` — a literal we
mint here, and who bumps it? **Recommendation:** `contract_ok` = all four mandatory verbs pass;
`import` recorded present/absent and never a failure; `contract_version` a literal `"1"`
minted in this ticket with the bump rule written next to it.

### 2. Assumptions I would otherwise make silently

- **The check records, it does not enforce.** Nothing at ingest or run time refuses an
  uncertified image. *If wrong:* ingest of the apex corpus starts failing 480 tasks the moment
  certification is stricter than reality.
- **Columns are nullable and existing rows stay uncertified** (`contract_ok`,
  `contract_checked_at`, `contract_version` all NULL until checked). *If wrong:* the migration
  needs a backfill and a NOT NULL, which changes its shape.
- **"An image with `contract_ok = false` cannot be recorded as certified" is a CHECK
  constraint**, e.g. `contract_ok IS NOT TRUE OR contract_checked_at IS NOT NULL`, not an
  application-layer rule. *If wrong:* the test in the acceptance block tests a different thing
  than the reviewer expects.
- **Per-verb detail is a child table** `environment_image_contract_checks(image_id, verb,
  status, detail, checked_at)`, verb as text, latest run only. *If wrong* (history wanted):
  needs a `check_run_id` and a different uniqueness rule.
- **The checker refuses, loudly, when docker is absent** — the opposite philosophy to
  `resolve_image()`, which never raises and records the failure on the result. Two modules in
  the same area with opposite failure contracts; worth stating deliberately rather than
  discovering in review.
- **`ge-minimal` lives at `images/minimal/Dockerfile`**, mirroring `images/verifier/Dockerfile`,
  tagged `ge-minimal:0.1.0`, verbs named `ge-*`, and it contains **zero MCP servers** — so
  "advertises 0 names, dispatcher present, exits non-zero on unknown name" must count as a
  pass. *If wrong:* every acceptance number changes.

### 3. Ticket defects

**D1 — the acceptance command names a CLI that does not exist.**
`services/api/src/ge_api/cli.py` is `ge-ingest`: argparse (its own docstring says "argparse
rather than typer: `ge-api` has no CLI framework in its dependencies"), two subcommands,
`dataset` and `job`, scoped to "load a Harbor dataset or job output into the index." There is
no `image` group. Separately, `cli/src/ng_cli/` is the *other* CLI (011's `ng task …`).
`uv run python -m ge_api.cli image check …` either bolts an unrelated verb onto `ge-ingest` or
invents a third CLI. **Must be decided before dispersal — 018 collides here identically.**

**D2 — "the executables exist on `PATH`" contradicts SPEC §5.3f's own naming rule.** See Q1.

**D3 — "for each name the image advertises" describes a mechanism that does not exist.**
See Q2, verified.

**D4 — "collect produces a single archive at the declared path" cannot be checked by exit
code.** Verified: `APEX_COLLECT_PATH=/nonexistent/dir/x.tgz apex-collect` prints
`collected  to /nonexistent/dir/x.tgz` and **exits 0 with no file created**. The script's last
statement is `echo`, `tar`'s status is discarded, and stderr is suppressed with `2>/dev/null`.
A checker that trusts the exit code certifies a `collect` that silently produces nothing —
precisely the "tasks that grade empty" failure §5.3f exists to catch. The criterion must be:
file exists, `tar tzf` succeeds, member list non-empty. Say so in the ticket.

**D5 — "`stage` exits non-zero until staging completes" is apex-shaped and untestable on
`ge-minimal`.** See Q5.

**D6 — `import` is dead in the agent path, and both the ticket and the SPEC describe it
wrongly.** SPEC §5.3f's table says `import` runs "background, via `entrypoint`", and
`apex-import`'s own header says "Runs in the background from apex-entrypoint." **False in
0.2.0.** `apex-entrypoint` is `mkdir -p /apex /filesystem /.apps_data /logs/... ; exec "$@"`
and calls nothing. `cw134-aditi-01/task.toml` sets `APEX_TASK_ID`/`APEX_WORLD_ID` but its
healthcheck is `apex-stage`; the only consumer of `apex-import` is the **grader** Dockerfile.
Certifying `import` by `command -v` alone certifies a stale binary. Either downgrade it to
"present, unexercised" or drop it from the check, and correct the SPEC.

**D7 — three different numbers are called "the image size", and the DB stores the smallest.**
Ticket says 20.7 GB; disk usage is 20.8 GB; `docker image inspect .Size` — the field
`services/api/src/ge_api/services/images.py` writes into `size_bytes` — is **5.42 GB**. Any
acceptance or note quoting "20 GB" is not measuring the stored column.

**D8 — the negative control needs a network pull.** `python:3.12-slim` is not on this machine
(local: postgres:16, postgres:18-alpine, ubuntu:24.04, alpine, minio ×2, apex ×3,
ge-verifier:0.1.0, a3dbg). `ubuntu:24.04` is already present and makes the test offline-safe.

**D9 — estimate M looks light** for: a Dockerfile, five verb scripts, a manifest format, a
checker, a migration, a CLI home, and two test files. Not blocking; flagging.

### 4. File ownership

**Owns outright**
- `services/api/src/ge_api/services/image_contract.py` *(new)*
- `services/api/tests/test_image_contract.py` *(new)*
- `images/minimal/Dockerfile`, `images/minimal/runtime/ge-*` *(new dir)*
- `scripts/check-image.py` *(new, if that route is chosen over a CLI subcommand)*

**Shared — collision risk**
- `services/api/src/ge_api/db/tables/catalog.py` — adds contract columns to
  `EnvironmentImage` (`:333`) and a child table. **017 edits the same class** (`image_origin`,
  corpus FK); **018 adds tables to the same file.**
- `services/api/tests/test_environment_images.py` — **already exists**; 012 and 017 both
  extend it.
- CLI home (see D1) — **contended with 018**.
- `SPEC.md` §5.3f — contended with 017's §5.3e/§5.3f amendment.

**Migration: yes.** `services/api/migrations/versions/…_image_contract.py`. Current head is
`e7a2c8b41f36` (`20260817_2130_environment_images`). **012, 017, and 018 all revise the same
head — their linearization must be fixed before dispersal or three worktrees produce three
branch heads.**

---

## 018 — Build a task's agent image on demand from its MCP selection

### 1. Blocking questions (7)

**Q1. "The five verbs come from the base; composition only adds `mcp <name>` handlers" is not
achievable on apex's design, and is not even true of two of the verbs. What replaces it?**

Verified in the source:
- `apex-mcp` is **one monolithic bash `case`** living in a base layer. Per server it hardcodes
  the package dir, the entry module, and 1–4 environment variables (`APP_FS_ROOT=/filesystem`,
  `STATE_LOCATION=/.apps_data/fmp`, `EDGAR_OFFLINE_DATA_DIR=…`). Adding an MCP means editing a
  base-layer file, which invalidates every layer after it — the exact opposite of "each MCP in
  its own layer, adding a fourth rebuilds one layer."
- `apex-collect` hardcodes `tar czf "$OUT" filesystem .apps_data app/answer.md …`, and
  `apex-stage` hardcodes the same two subsystem names. **Which directories exist and must be
  snapshotted is a function of which MCPs are installed.** So `stage` and `collect` are *not*
  MCP-independent.

Options:
- **A. Drop-in dispatch.** `ge-mcp <name>` execs `/opt/ge/mcp/<name>/run`. Each MCP layer drops
  `run` + `env` + `roots` into its own directory. `ge-stage` / `ge-collect` glob
  `/opt/ge/mcp/*/roots`. The base never changes for any selection.
- **B. Generated dispatcher.** Composition regenerates one `ge-mcp` in a final ~20 KB layer.
  Simpler; the base-owns-the-verb claim survives in spirit, cache cost is negligible.
- **C. As written** — the base knows every MCP, i.e. no composition at all.

**Recommendation: A.** It is the only shape where "adding a fourth MCP rebuilds one layer" is
literally true, and it makes `stage`/`collect` selection-independent *by construction* rather
than by assertion. **This bullet of the ticket needs rewriting**, and because the drop-in
layout must ship in `ge-minimal`, **018 depends on 012's design, not just its checker.**

**Q2. Where do MCP components come from? There is no source today.** `catalog/` is empty;
`registry_components` has no MCP rows and nothing publishes them; `mcp_intake` records
`repo_url` + `source_commit` but **no build recipe** — no install command, no entry point, no
env, no apt deps. The only real MCPs on disk live in a *different repo*
(`/Users/djb/Projects/datasets/.../environment/mcps/`).

- **A.** Vendor 2–3 tiny fixture MCPs into this repo (`images/mcp-fixtures/{echo,clock}`) —
  hermetic, fast, real tests.
- **B.** Build against apex's `environment/mcps/{filesystem,documents}` by absolute path —
  real, but couples the repo to a sibling checkout and costs ~0.9 GB per MCP.
- **C.** `git clone --depth 1` at the pinned SHA at build time — matches §5.4's story, needs
  network in every test.

**Recommendation: A for fixtures and the acceptance suite, C as the production path**, with
one descriptor format serving both. **Until this is decided the acceptance suite is
unwritable.**

**Q3. What is in the MCP component descriptor, and where does it live?** This is the real new
schema. From the evidence it needs: the `mcp <name>` token, source pin (component version *or*
repo+SHA), install command, entry command, env map, **declared state roots** (Q1), and apt
packages. Options: a new `mcp_components` table; columns on `registry_components`; or a
descriptor file inside the component's content-addressed bundle referenced by digest.
**Recommendation: the descriptor file** — `RegistryComponent`'s own docstring says it
"deliberately does *not* embed a per-kind manifest blob: kind-specific content is
content-addressed in object storage and referenced by digest." The build spec then pins
`(component_id, version, digest)` and the digest covers the descriptor.

**Q4. Which canonical serialization, exactly?** The ticket says "reuse the bundle digest's
canonicalization discipline, not invent a second one." **There is no record canonicalizer to
reuse.** The only digest discipline in the repo is `harbor_content_digest()`
(`services/api/src/ge_api/services/bundles.py:155`), which hashes a *file tree*
(`relpath\0filesha\n` per file, sorted). Grepping `ge-core` for `sort_keys`/`canonical` finds
one YAML dump in `local_runner.py`. Options: **A.** JCS / RFC 8785 JSON → sha256 →
`sha256:<hex>`; **B.** render the spec to a directory and reuse `harbor_content_digest`
literally; **C.** TOML with a documented field order. **Recommendation: A**, with the exact
preimage written down (field set, null encoding, list ordering).

**Q5. Is the base pinned by tag or by digest inside the build-spec digest?** By tag
(`ge-minimal:0.1.0`) means rebuilding the base silently changes the bytes behind an unchanged
spec digest — the mutable-tag failure §5.3e exists to prevent, one layer up. By digest means
every base rebuild invalidates every composed image (correct, expensive). Same question for
apt package versions: if they float, "same spec digest" does not mean "same bytes" and the
cache key is lying. **Recommendation: pin the base by digest, store the tag alongside for
legibility, and be explicit that we content-address the *spec* and record the *resolved image
digest* separately** — that separation is what makes the two-run cache-hit test meaningful.

**Q6. Where does the cache live, and does a composed image ever leave the build host?**
Verified: Harbor has no composition support, and 018 excludes registry push. So "the cache" is
`docker image inspect ge-composed:<spec-digest>` on one machine. But §8.7 explicitly plans GKE
execution plus "an image registry with warm caches for popular app combinations", and 017 will
correctly stamp a registry-less image not-portable. **A composed image as scoped cannot run
anywhere except the laptop that built it.** Options: **A.** accept local-only for this wave and
document that composed tasks are unrunnable off the builder; **B.** push to a local registry
container (`localhost:5000`) now, so `registry_host` is non-NULL and the tag/digest scheme
never has to change; **C.** a real registry. **Recommendation: B** — small, exercises the
portable path, keeps 017's signal honest.

**Q7. When is a composed image built — authoring time, submission, or run time?** 017 says
"ephemeral in principle, cached by build-spec digest in practice", which does not decide it.
Run time means the worker needs a docker daemon and build rights; authoring time means an
image can be GC'd out from under a stored task. **Recommendation: build at
authoring/submission, record the row, and treat a missing image at run time as
rebuildable-from-spec** — which is the entire point of storing the spec.

### 2. Assumptions I would otherwise make silently

- **The tag is `ge-composed:<truncated-spec-digest>` and the full digest is stored in a
  column**, never parsed back out of the tag. *If wrong:* changing the truncation length
  breaks lookups silently.
- **012's checker is called as a Python API, not a subprocess.** 018 must certify every
  composed image inline. *If wrong:* 012 ships CLI-only and 018 shells out to it, which is
  slow and untestable. **Tell 012's owner to expose a function.**
- **A certification failure writes the row with `contract_ok = false`, exits non-zero, and
  deletes the built image.** 018 says "not recorded as usable"; 012's acceptance wants
  `contract_ok = false` rows to be *recordable*. These read as contradictory. *If wrong:* the
  acceptance test in one ticket fails the invariant in the other.
- **`--spec <fixture.toml>` is a plain file path and compose works with no DB round-trip**;
  the DB write is a second, separable step. *If wrong:* the acceptance command needs a live
  Postgres.
- **System packages are declared per-MCP and installed in that MCP's own layer.** The ticket's
  "base and system packages first, MCP servers last" ordering assumes a single global package
  set — which conflicts with per-MCP declarations and destroys cross-selection cache reuse if
  taken literally. *If the ordering bullet is normative, say which reading wins.*
- **`apt-get update` inside a per-MCP layer is acceptable**, and the bytes are therefore not
  reproducible over time even at a fixed spec digest. *If bit-reproducibility is expected*,
  this needs a pinned snapshot mirror and becomes a much larger ticket.
- **"A spec naming an unknown MCP fails before any build starts"** means resolution against
  whichever source Q2 picks, exiting non-zero and listing every unresolved name.

### 3. Ticket defects

**D1 — "the five verbs come from the base … composition only adds `mcp <name>` handlers" is
factually wrong for `stage` and `collect`.** Both hardcode `/filesystem` and `/.apps_data`,
i.e. MCP state roots (verified in `apex-stage` lines 31–46 and `apex-collect` lines 30–37).
Add an MCP with a new state root, leave `collect` alone, and you get a task that grades against
a snapshot missing that MCP's data — silently. This bullet will be implemented literally if it
is not rewritten.

**D2 — `apex-mcp` cannot be the model for per-layer MCP addition.** It is a single base-layer
bash `case` carrying per-server env. The stated layer-cache property is unachievable on that
design. See Q1.

**D3 — "if a composed image approaches apex's 20 GB, the base has absorbed something that
belongs in a layer" is a wrong diagnostic, and will cause a misdiagnosis.** Measured:
`/app/mcp_servers` is **8.9 GB across 11 venvs**; the apt base layer is 1.88 GB and the debian
base 109 MB. The bulk of each venv is the *same* shared dependency set duplicated per venv —
one venv alone holds `_polars_runtime_32` 194 M, `nodejs_wheel` 200 M, `basedpyright` 70 M,
`litellm` 61 M — much of it dev tooling pulled in by `uv sync --all-extras`.
**Size is an MCP-layer problem, not a base problem.**

**Realistic answer to "how big is ge-minimal + 3 MCPs?", built apex-style:**
~150 MB base + ~250 MB python/uv + 3 × 0.6–1.0 GB venvs ≈ **2.5–3.5 GB**; ≈ **4.5–5 GB** if
`code` is one of the three (its venv alone is 1.7 G, its layer 4.14 GB); **plus ~640 MB** if
any of sheets/pdfs/slides drags in LibreOffice (275 M) and chromium (366 M). **Not "small."**
The ticket should set a numeric budget and require `--no-dev` / no-extras plus a shared wheel
cache or shared venv, or it trips its own tripwire and blames the wrong layer.

**D4 — same nonexistent-CLI problem as 012.** `uv run python -m ge_api.cli image compose` —
`ge_api.cli` is argparse `ge-ingest` with `dataset` and `job` only. **012 and 018 both add an
`image` subcommand to the same nonexistent group.** Guaranteed collision unless one ticket
creates the group and the other extends it.

**D5 — "reuse the bundle digest's canonicalization discipline, not invent a second one" points
at something that does not apply.** `harbor_content_digest` is a file-tree manifest hash, not a
record canonicalizer. As written the note misleads whoever implements it. See Q4.

**D6 — the end-to-end acceptance is not achievable under `depends_on: [012, 017]`.** "A task
authored against a two-MCP composed image runs through `harbor run` and grades, using the same
code path as an apex task" needs a runnable bundle, a rubric, a verifier image, and a working
local Harbor loop — i.e. **011**, and for "same code path" **014/015**. Either add the
dependency or downgrade the criterion to "`harbor run` reaches the agent and the collect hook
fires."

**D7 — local-only builds make composed images unrunnable under §8.7's GKE substrate.** The
ticket frames `registry_host = NULL` as "correctly reports not yet portable", which is honest
but leaves composed images useful on exactly one machine, while §8.7 names an image registry
with warm caches as required plumbing. See Q6.

**D8 — size accounting mismatch, shared with 012.** `docker image inspect .Size` (what
`images.py` stores) reports **5.42 GB** for apex, not 20.6/20.8 GB. A size check written
against the DB column is comparing against a different number than the ticket's prose.

**D9 — minor: the base shipping `import` ships a verb nobody calls.** Apex's `import` fetches a
world from a URL and is consumed only by the *grader* image; the agent path never invokes it
(see 012-D6). Decide whether `ge-minimal` implements it at all. Interacts with 012-Q6.

### 4. File ownership

**Owns outright**
- `services/api/src/ge_api/services/image_compose.py` *(new)*
- `services/api/src/ge_api/services/image_spec.py` *(new — canonicalization + digest)*
- `services/api/tests/test_image_compose.py` *(new)*
- `images/mcp-fixtures/**` *(new, if Q2-A)*

**Shared — collision risk**
- `services/api/src/ge_api/db/tables/catalog.py` — new tables (`image_build_specs`,
  `image_build_spec_mcps`, possibly `mcp_components`). **Same file as 012 and 017.**
- CLI home — **contended with 012** (see D4).
- `images/minimal/**` — **read-only for 018, owned by 012.** But 018 needs the drop-in
  dispatch layout (Q1-A) to exist there, so this is a design dependency, not just a code one.
- `SPEC.md` §8.4c — contended with 017's §5.3e/§5.3f amendment.

**Migration: yes**, and it is the **third** in this cluster. 012, 017, and 018 all revise head
`e7a2c8b41f36`. Serialize them before dispersal.

---

## Cross-cutting note for the lead

**012 and 018 cannot be dispersed to independent worktrees as written.** Two artifacts have to
be agreed *first*, because both tickets consume them and neither ticket currently owns them:

1. **The contract manifest schema** (012-Q1) — `/etc/ge-contract.json`: contract version, verb
   paths, advertised MCP names. 012's checker reads it, 018's builder writes it, and §5.3f's
   `task.toml` generator depends on it.
2. **The MCP drop-in layout** (018-Q1) — `/opt/ge/mcp/<name>/{run,env,roots}`, globbed by
   `ge-stage` and `ge-collect`. It must ship in `ge-minimal`, which 012 builds.

Get those two written down and 018's dependency on 012 becomes a clean handoff. Skip it and
one of the two worktrees rewrites the other's image.
