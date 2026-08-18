---
id: 012
title: Certify a base image against the five-verb contract
spec: "D16, §5.3f, §5.3e"
depends_on: []
estimate: M
---

## Context
D16 makes every environment base image implement the same five verbs — `entrypoint`,
`stage`, `mcp <name>`, `collect`, optional `import` — so task bundles stay structurally
identical across images and `task.toml` can be generated mechanically. The spec is blunt
about the failure modes: an image missing `collect` produces tasks that grade empty, and one
whose `stage` does not block produces flaky races. Both are supposed to fail at review,
mechanically. Nothing checks this today; `environment_images` records identity and
provenance but says nothing about capability.

## Scope
In:
- A checker (CLI subcommand or script under `scripts/`) that, given an image reference,
  verifies each verb: the executables exist on `PATH`, `stage` exits non-zero until staging
  completes (the healthcheck barrier), `collect` produces a single archive at the declared
  path, and `mcp <name>` starts a server over stdio for each name the image advertises.
- Record the outcome on `environment_images`: `contract_version`, `contract_checked_at`,
  `contract_ok`, and the per-verb detail as a small normalized child table or a text summary
  (this is category B — do not reach for a jsonb blob).
- Run it against `apex-agents-env:0.2.0` (present locally, 20.7 GB) and record the result.
- A `ge-minimal` stub image and its check run, proving the contract "degrades cleanly to
  almost-nothing" (§5.3f item 3) rather than being apex-shaped by accident.

Not in:
- Building the app catalog, or any second base image beyond `ge-minimal`.
- Security scanning of images (§5.4 catalog promotion) — that is a different review.

## Acceptance
```
uv run python -m ge_api.cli image check apex-agents-env:0.2.0     # or scripts/check-image.py
```
exits 0 and prints one line per verb with `ok`/`missing`, including `collect: ok
(/usr/local/bin/apex-collect)`. Running it against `python:3.12-slim` exits non-zero and
reports all five verbs missing.

```
psql -U ge -d ge -c "select reference, contract_ok, contract_checked_at from environment_images"
```
shows `apex-agents-env:0.2.0 | t | <timestamp>`.

```
uv run pytest services/api/tests/test_environment_images.py -q
```
passes, including a test that an image with `contract_ok = false` cannot be recorded as
certified.

## Notes
- Existing tables: `EnvironmentImage` (`services/api/src/ge_api/db/tables/catalog.py:333`)
  and `TaskEnvironmentImage` (`:424`). Resolution logic: `services/api/src/ge_api/services/images.py`.
- Apex's verbs are visible in a real bundle: `[[verifier.collect]] command =
  "/usr/local/bin/apex-collect"` and the `[environment.healthcheck]` hook — see
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/cw134-aditi-01/task.toml`.
- §5.3f explains why each verb encodes a Harbor constraint (upload only happens when
  `docker_image` is set *and* `environment/` has no Dockerfile; the healthcheck is the only
  hook late enough to see the upload and early enough to block the agent). The checker's
  error messages should say which constraint a missing verb violates.

## Review

Implemented. `make check`: **651 passed, 3 deselected, 1 warning in 28.00s** (lint clean).
Docker suite: `make test-docker` → **3 passed, 649 deselected**.

### Acceptance, amended — and why

**The ticket's first two acceptance criteria are wrong about apex, and are amended here
rather than satisfied.** They say `image check apex-agents-env:0.2.0` exits 0 with
`collect: ok`, and that the `environment_images` row reads `contract_ok = t`. It does not,
and it should not.

Verified against the real image:

```
$ APEX_COLLECT_PATH=/nonexistent/dir/x.tgz apex-collect
collected  to /nonexistent/dir/x.tgz
$ echo $?
0
$ ls /nonexistent/dir/x.tgz
ls: cannot access '/nonexistent/dir/x.tgz': No such file or directory
```

`apex-collect` runs under `set -uo pipefail` with no `-e`, sends `tar`'s stderr to
`/dev/null`, discards `tar`'s status, and ends on an `echo`. Given a path it cannot write it
reports success and produces nothing. Downstream in separate-verifier mode the grader sees a
collect that succeeded and an artifact that is empty, and the task grades empty with no error
anywhere. That is *the* failure §5.3f consequence 1 names — "an image missing `collect`
produces tasks that grade empty ... fail at review, mechanically" — in the exact image the
certification was written for. A checker that certifies it certifies nothing.

So the `collect` verb is two probes and both are mandatory: an archive probe (writable path →
file exists, non-empty, `tar tzf` lists ≥1 member) and an error-reporting probe (unwritable
path → must fail loudly). Apex passes the first and fails the second. **Amended acceptance:**

```
$ uv run python -m ge_api.cli image check apex-agents-env:0.2.0
image              apex-agents-env:0.2.0
digest             sha256:f49e3d70638b6a07ddaccd160399d99d4a4231b8e4598bb07c127fcd486ac6c0  5.42 GB
contract version   1
verb paths from    discovered (prefix 'apex')
advertises         (no MCP servers)

entrypoint: ok (/usr/local/bin/apex-entrypoint)
    exec'd /bin/true and exited 0
stage:      ok (/usr/local/bin/apex-stage)
    stage_release: no state roots declared, so the release half was not exercised; pass --state-root to check it; stage_barrier: exits 1 while the upload is incomplete
mcp:        ok (/usr/local/bin/apex-mcp)
    mcp_dispatch: rejects an unknown server name (exit 2)
collect:    failed (/usr/local/bin/apex-collect)
    collect_reporting: SILENT FAILURE: exited 0 having written nothing to an unwritable declared path. A verifier reads this as a successful snapshot and grades an empty artifact: du: cannot access '/nonexistent-ge-contract-check/dir/collected.tgz': No such file or directory collected  to /nonexistent-ge-contract-check/dir/collected.tgz; collect_artifact: one archive, 3 members, 175 bytes
import:     ok (/usr/local/bin/apex-import)
    present; refuses to run without its input (exit 1). Not exercised: a real fetch needs a network, which certification deliberately does not have

contract_ok        false
EXIT=1
```

The negative control passes as written:

```
$ uv run python -m ge_api.cli image check python:3.12-slim
image              python:3.12-slim
digest             sha256:2c941e860699f878900b0edc2403613c234d4b32eda3cc9fa7036991a2a63c4a  0.04 GB
contract version   1
verb paths from    none
advertises         (no MCP servers)

entrypoint: missing
    python:3.12-slim declares no /etc/ge-contract.json and carries no complete `<prefix>-{entrypoint,stage,mcp,collect}` family on PATH
stage:      missing
    ...
mcp:        missing
    ...
collect:    missing
    ...
import:     missing
    ...

contract_ok        false
EXIT=1
```

(D8 in `questions/images.md` said this needed a network pull. It pulled fine; the test is
`skipif`-guarded on the image being present, so it degrades on an offline machine.)

`ge-minimal:0.1.0`, built in this ticket, is the positive control — and the thing that makes
apex's failure a defect rather than an impossible bar:

```
$ uv run python -m ge_api.cli image check ge-minimal:0.1.0
verb paths from    manifest
advertises         echo

entrypoint: ok (/usr/local/bin/ge-entrypoint)
    exec'd /bin/true and exited 0
stage:      ok (/usr/local/bin/ge-stage)
    stage_barrier: exits 1 while the upload is incomplete; stage_release: exits 0 once the world is staged
mcp:        ok (/usr/local/bin/ge-mcp)
    mcp_dispatch: rejects an unknown server name (exit 2); echo: completed an initialize handshake over stdio
collect:    ok (/usr/local/bin/ge-collect)
    collect_artifact: one archive, 10 members, 329 bytes; collect_reporting: exits 1 when it cannot write the declared path
import:     ok (/usr/local/bin/ge-import)
    present; refuses to run without its input (exit 1). ...

contract_ok        true
EXIT=0
```

47 MB against apex's 5.42 GB, same code path, one passes.

**Third acceptance criterion**, verbatim:

```
$ psql -U ge -d ge -c "select reference, contract_ok, contract_checked_at from environment_images"
        reference         | contract_ok |      contract_checked_at
--------------------------+-------------+-------------------------------
 apex-agents-grader:0.2.0 |             |
 apex-agents-env:0.2.0    |             |
 apex-agents-env:0.2.0    | f           | 2026-08-17 20:17:45.163653-04
 ge-minimal:0.1.0         | t           | 2026-08-17 20:17:45.882428-04
 python:3.12-slim         | f           | 2026-08-17 20:17:46.554528-04
(5 rows)
```

**Fourth**, `uv run pytest services/api/tests/test_environment_images.py -q` → `13 passed`,
including `test_an_image_with_a_failed_contract_check_is_not_certified`. The behavioural half
is in the new `services/api/tests/test_image_contract.py` (28 tests, 3 of them `docker`).

### Blocking questions from `questions/images.md`, answered

- **Q1 (no fixed verb names).** Took **B**, the image-declared manifest, at
  `/etc/ge-contract.json`: contract version, absolute path per verb, advertised MCP names,
  the env vars `stage` and `collect` read, and the state roots. **With one addition the
  harvest did not propose and 018 should know about:** a *fallback*, so apex needs no derived
  tag at all. The checker finds any `<p>-entrypoint` on `PATH` whose `<p>-stage`, `<p>-mcp`,
  `<p>-collect` siblings exist, and derives the env vars from the same prefix
  (`APEX_STAGE_DIR`, `APEX_COLLECT_PATH` — the convention apex already follows). Two
  complete families in one image is an error, not a guess. So no derived apex tag is built,
  and 017's `image_origin` ambiguity does not arise.
- **Q2 (no MCP advertisement).** Manifest first; then an *opportunistic* `mcp --list`
  (`ge-minimal` implements it, apex exits 2, which reads as "no list support" and not as a
  failure); then `--mcp-server NAME` flags; then zero names. `--list` is deliberately **not**
  a sixth required verb — that would fail apex for Q1-A's reason.
- **Q3 (what "starts a server over stdio" means).** Took **(b)**: a real JSON-RPC
  `initialize` over stdin with a `serverInfo` reply, bounded by `--mcp-timeout` (default 30s).
  A timeout reports "started and then said nothing" distinctly from a non-zero exit.
  **Sub-question answered: the checker `mkdir -p`s every declared state root before probing,
  and servers are expected to start against existing but empty roots.** Staging a synthetic
  *world* would make certification depend on world data no base image ships.
- **Q4 (where it executes).** Two `docker run`s per image — one discovery, one probe —
  never one per verb. `--network none` on both, so certification is hermetic. `--skip-mcp`
  exists and reports `mcp: skipped`, which is **not** a pass: `contract_ok` requires a run
  that skipped nothing.
- **Q5 (`stage` when there is nothing to stage).** Took **B**: `GE_STAGE_EXPECT=1`.
  `ge-stage` exits 1 while an expected upload has not landed and exits 0 immediately when no
  world is declared, so the barrier stays real *and* a worldless task does not die on 120
  failed healthchecks. Apex has no such variable, so its barrier is asserted the way it
  implements it — non-zero while nothing is staged — and the checker says which half it
  exercised rather than implying both.
- **Q6 (`contract_ok` with an optional verb; who owns `contract_version`).** As recommended:
  `contract_ok` = the four mandatory verbs pass; `import` is recorded and never fatal
  (**including when it fails** — an `import` that exits 0 with no source URL is reported
  `failed` and still certifies); `contract_version` is the literal `"1"`, minted in
  `image_contract.py` with the bump rule written next to it.

### Ticket defects, dispositions

- **D1 (the CLI does not exist).** Created `image` as a **group** under `ge_api.cli`, not a
  flat verb, so 018 adds `image compose` beside `image check` without a rename. `ge-ingest`'s
  module docstring is amended with the rule that keeps it coherent: this binary is what an
  *operator* runs against the index, `ng` is what a *contributor* runs against a task.
  **018: extend, do not create.**
- **D2, D3, D5.** Resolved by Q1/Q2/Q5 above.
- **D4 (collect cannot be checked by exit code).** The heart of the ticket. Done, and it is
  what fails apex.
- **D6 (`import` is dead in the agent path).** Confirmed: `apex-entrypoint` is
  `mkdir -p ...; exec "$@"` and calls nothing. Recorded as **present-but-unexercised**, with
  the reason in the detail string, and it can never fail certification. **SPEC §5.3f's table
  row saying `import` runs "background, via `entrypoint`" is wrong for 0.2.0 and was not
  corrected here** — SPEC.md is contended with 017 (see Deferred).
- **D7 (three numbers called "the image size").** Confirmed. `docker image inspect .Size`,
  which is what `images.py` stores, reads **5,422,973,790** for the current apex digest —
  exactly the harvest's 5.42 GB. Nothing in this ticket quotes 20 GB.
- **D8 (negative control needs a pull).** Pulled; test is `skipif`-guarded.
- **D9 (estimate M is light).** Correct. It was a Dockerfile, six runtime scripts, an MCP
  server, a manifest format, a checker, a migration, a CLI group, and two test files.

### Findings beyond the ticket

**1. `apex-agents-env:0.2.0` named two different byte sets on this machine today.** Not
something this ticket caused, and worth someone's attention:

```
 apex-agents-env:0.2.0 | sha256:d3260ca7...efba | local_image_id | 5418564094 | 16:39
 apex-agents-env:0.2.0 | sha256:f49e3d70...c6c0 | local_image_id | 5422973790 | 20:17
```

Same tag, 4.4 MB apart, four hours apart. This is precisely the mutable-tag failure §5.3e
exists to prevent, observed live, and the `(reference, resolved_digest)` unique constraint
handled it correctly — a second row rather than an overwrite of the row earlier trials ran
against. I did not rebuild apex and cannot account for the change. **Any conclusion drawn
from "the apex image" without a digest beside it is now unsafe.**

**2. `resolve_image()`'s 30s inspect timeout is reachable under load.** Two `image check`
runs issued concurrently produced one report reading `digest (unresolved)`. Re-run serially,
it resolved. Behaviour is correct by design (record, never fatal), but the report printed a
conclusion without the fact behind it — `render()` now prints `resolution_error` alongside.

**3. The repo's lint gate was red before this ticket.** `packages/ge-core/src/ge_core/
adapters/local_storage.py` was committed unformatted in `376a305` (ticket 005), so
`make check` failed at `ruff format --check` for every agent in this wave. Fixed here by
running the formatter — a pure formatting change, no logic touched, outside my file
ownership. 005's owner should know.

### Deferred, with reasons

- **SPEC §5.3f is not amended.** Two changes are warranted — `import` does not run "background,
  via `entrypoint`" (D6), and the contract needs the manifest written into it — but SPEC.md is
  contended with 017's §5.3e/§5.3f edit and a second writer would collide. **Handing this to
  the integrator**, with both edits specified above.
- **No enforcement anywhere.** Certification records; nothing at ingest or run time refuses an
  uncertified image, and the apex corpus is unaffected. Deliberate, per the harvest's stated
  assumption. If enforcement lands later, note that apex currently fails and 480 tasks name it.
- **Check history is not kept.** `(image_id, verb)` is the primary key, so re-checking replaces.
  History needs a `check_run_id` and a different uniqueness rule; nothing asks for it yet.
- **Apex's MCP servers are not handshake-probed by default.** Apex advertises nothing (no
  manifest, no `--list`), so only its dispatcher is checked. `--mcp-server filesystem_server`
  probes one for real; eleven cold `uv` venv starts is not something to put in the default path.
- **`ge-minimal`'s `import` is not exercised end to end.** A real fetch needs a network, which
  certification deliberately does not have. Recorded as present-and-refusing, never as working.
- **Duplicate state-root basenames collide in `ge-stage`'s pristine copy** (`/a/state` and
  `/b/state` both land at `pristine/state`). No image does this; it needs a flattened name if
  one ever does.

### For 018

- `certify_image()` is a **Python API** (`services/api/src/ge_api/services/image_contract.py`),
  not CLI-only. Call it inline; do not shell out.
- `/etc/ge-contract.json`'s schema is fixed by this ticket and implemented in
  `images/minimal/ge-contract.json`. `_manifest_from_json` is the reader and rejects a manifest
  that omits a mandatory verb.
- The **MCP drop-in layout ships** in `ge-minimal`: `/opt/ge/mcp/<name>/{run,env,roots}`, with
  `ge-roots` unioning `/etc/ge-roots` and every `roots` file. `ge-stage` and `ge-collect` are
  selection-independent **by construction**, which is 018-Q1 option A. Adding an MCP is adding a
  directory; the base never changes.
- A failed certification is **recordable** (`contract_ok = false` plus per-verb rows) and exits
  non-zero. That resolves the contradiction the harvest flagged between the two tickets: 018 can
  build, certify, record the failure, and refuse to mark the image usable, without deleting the
  evidence.
