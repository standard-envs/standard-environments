# `ng` — the general-environments CLI

A **thin wrapper over `harbor`** (SPEC §4), not a replacement for it. `ng` owns
four things — the NG task profile, the submission validity gate, our grading
entry point, and platform I/O — and shells out for everything else.

Nothing here imports harbor. Every interaction is a subprocess, which is what
keeps `ng` from drifting into a second runner and keeps an NG task runnable by
stock `harbor run`.

## Commands

| Command | What it does | What it shells out to |
| --- | --- | --- |
| `ng task init <name>` | Scaffold a task, then add the `[ng]` profile, a pinned verifier image, and `tests/test.sh` | `harbor task init` |
| `ng task validate [dir]` | The §3.4 validity gate — five checks, non-zero exit on failure | `harbor run -a nop`, `harbor run -a oracle`, `harbor check` |
| `ng run -t <task> -a <agent> -m <model>` | Run a task and write the `runs/` sidecar | `harbor run` |
| `ng grade [tests]` | Score a workspace; also what a generated `test.sh` calls in-container | `rewardkit` |
| `ng criteria list` | Every criterion a rubric can call, built-in and ge-criteria | — |
| `ng doctor` | Report which external tools are installed | — |

`ng run` forwards unrecognised flags straight to `harbor run`, so the full
harbor surface stays reachable without `ng` mirroring it.

## The validity gate

`ng task validate` enforces SPEC §3.4:

1. **`nop` scores 0.0** — a task passable by doing nothing grades nothing.
2. **`solution/solve.sh` scores 1.0** — the rubric is satisfiable.
3. **Canary GUID present** in `instruction.md`.
4. **Schema-valid** `task.toml` + `[ng]` profile, with a pinned verifier image.
5. **LLM quality check** — delegated to `harbor check`, which already ships the
   rubric the spec wanted ported.

`--skip-run` and `--skip-quality` drop the expensive halves for a fast
structural pass in a pre-commit hook; CI should run the whole thing.

## What `ng task init` adds on top of harbor

```toml
# task.toml
[ng]
profile_version = "1"
review_state = "draft"

[verifier.environment]   # declaring this table is what selects separate mode
```

```dockerfile
# tests/Dockerfile -- this is how the platform image is selected
FROM ge-verifier:0.1.0
COPY . /tests
```

```bash
# tests/test.sh
exec rewardkit /tests
```

Vanilla Harbor ignores `[ng]`, so the task stays portable. `test.sh` is one
line, not the documented `uvx --with harbor-rewardkit rewardkit /tests`, because
the binary is already in the platform image and the install would be fatal under
`no-network`.

### Three things `ng task init` deliberately does not do

These were all learned by running real tasks, not by reading the schema:

1. **It does not set `[verifier.environment] docker_image`.** It looks like the
   right key and it is not: harbor then treats the image as owning `/tests` and
   skips uploading the task's own `tests/`, so grading dies with
   `/tests/test.sh: No such file or directory`. Harbor builds a separate
   verifier from `tests/` as the build context (SPEC §5.3), so the image is
   selected by `tests/Dockerfile`.

2. **It does not default to `network_mode = "no-network"`.** Harbor probes the
   Docker *daemon's* kernel for the nftables support that policy needs and
   rejects the task up front when it is missing — which is the case on Docker
   Desktop for macOS. Defaulting it on makes every scaffolded task unrunnable on
   a Mac. Pass `--no-network` in Linux CI. The zero-network-install property
   comes from the pre-baked image either way; the flag only *enforces* it.

3. **It does not guess your `artifacts`.** A separate verifier sees only copied
   artifacts, never live container state (SPEC §5.2a/D9), so every task must
   declare what the criteria grade:

   ```toml
   artifacts = [{ source = "/app/output.csv" }]
   ```

   Omit it and the verifier grades an empty workspace: every criterion scores
   0.0, which reads exactly like a hard task rather than a broken one. `ng task
   validate` fails a separate-verifier task that declares none.

## Install

```bash
uv sync                       # from the repo root; `ng` lands on PATH
ng doctor                     # confirm harbor, rewardkit, and docker are visible
```

`harbor` must be installed separately (`uv tool install harbor`). `ng grade`
prefers a `rewardkit` already on PATH — the case inside the verifier image —
and falls back to `uvx` outside it.
