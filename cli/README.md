# `se` — the Standard Environments CLI

A **thin wrapper over `harbor`** (SPEC §4), not a replacement for it. `se` owns
four things — the ge task profile, the submission validity gate, our grading
entry point, and platform I/O — and leaves task execution to Harbor.

Nothing here imports Harbor. Task initialization uses ge-core's reviewed
snapshot of the pinned Harbor scaffold so the CLI and API write identical
bytes; execution remains a subprocess and every ge task stays runnable by
stock `harbor run`.

## Commands

| Command | What it does | What it shells out to |
| --- | --- | --- |
| `se task init <name>` | Write the shared pinned Harbor-native scaffold used by API authoring | — |
| `se task validate [dir]` | The §3.4 validity gate — five checks, non-zero exit on failure | `harbor run -a nop`, `harbor run -a oracle`, `harbor check` |
| `se run -t <task> -a <agent> -m <model>` | Run a task and write the `runs/` sidecar | `harbor run` |
| `se grade [tests]` | Score a workspace; also what a generated `test.sh` calls in-container | `ge-rewardkit` |
| `se criteria list` | Every criterion a rubric can call, built-in and ge-criteria | — |
| `se doctor` | Report which external tools are installed | — |
| `se auth --url <site>/api/ge` | Store an API key (`ge-sk-...`, from Settings > API keys), mode 0600 | — |
| `se push <dir>...` | Upload Harbor's publishable files of task dirs, or folders of them, to your private My tasks; refuses symlinks and credential-shaped content, including inside shipped archives | — |
| `se push --allow <glob> <dir>...` | Ship reported paths you checked hold no real credential (a repo's test fixtures); each one is printed | — |
| `se push --repo <github-url> <dir>...` | Once a task has uploaded, say whether that GitHub repository is connected in Settings > Repositories, which lets Import evals refresh the tasks from its newest commit; it never connects one itself | — |
| `se push --trust <dir>...` | Also record each private version's clean local nop/oracle gate as a trust receipt; running does not need it | `harbor run -a nop`, `harbor run -a oracle` |

`se run` forwards unrecognised flags straight to `harbor run` except `--yes`.
That flag grants task-controlled host-environment access, so use Harbor directly
when interactive consent is intended; only the validity gate may auto-confirm
through its sanitized launcher.

## The validity gate

`se task validate` enforces SPEC §3.4:

1. **`nop` scores 0.0** — a task passable by doing nothing grades nothing.
2. **`solution/solve.sh` scores 1.0** — the rubric is satisfiable.
3. **Canary GUID present** in `instruction.md`.
4. **Schema-valid** `task.toml` + `[ge]` profile, with a pinned verifier image.
5. **LLM quality check** — delegated to `harbor check`, which already ships the
   rubric the spec wanted ported.

`--skip-run` and `--skip-quality` drop the expensive halves for a fast
structural pass in a pre-commit hook; CI should run the whole thing.

A judged rubric uses the reviewed `--judge`/`--judge-model` selectors. Supply
provider material with `--judge-env-file`, an owner-owned mode-0600 JSON
`RoleCredentialChannel` (`{"env": {...}, "unset": [...]}`). Values are copied
to the verifier's one-shot private channel and never placed in argv or Harbor's
ambient environment. Automated Harbor consent is intentionally unavailable to
generic CLI callers; the validity gate owns the only `--yes` path and couples
it to that sanitized launch boundary.

## What `se task init` writes

```toml
# task.toml
[ge]
profile_version = "1"
review_state = "draft"

[verifier.environment]   # declaring this table is what selects separate mode
```

```dockerfile
# tests/Dockerfile -- this is how the platform image is selected
FROM ge-verifier:0.4.6
COPY . /tests
```

```bash
# tests/test.sh
exec ge-rewardkit /tests
```

Vanilla Harbor ignores `[ge]`, so the task stays portable. `test.sh` is one
line, not the documented `uvx --with harbor-rewardkit rewardkit /tests`, because
ge-rewardkit is already in the platform image and the install would be fatal under
`no-network`.

### Three things `se task init` deliberately does not do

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
   0.0, which reads exactly like a hard task rather than a broken one. `se task
   validate` fails a separate-verifier task that declares none.

## Install

```bash
uv sync                       # from the repo root; installs `se` (and the older `ge`) in .venv
uv run se doctor              # confirm harbor, ge-rewardkit, and docker are visible
```

`harbor` must be installed separately (`uv tool install harbor`). `se grade`
requires `ge-rewardkit` on PATH — the case inside the verifier image — and does
not fall back to plain Rewardkit, whose judge failure boundary is unsafe.
