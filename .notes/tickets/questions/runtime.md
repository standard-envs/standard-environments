# Question harvest — runtime cluster (011, 014, 015, 016)

Harvested 2026-08-17 against the real repo and the real Harbor install. Everything below
labelled "verified" was checked by running a read-only command, not by reading the ticket.

**Environment facts established once, used by every ticket below:**

| Fact | Evidence |
|---|---|
| Harbor 0.21.0 on PATH at `/Users/djb/.local/bin/harbor` | `harbor --version` |
| `apex-agents-env:0.2.0` 20.8 GB, `apex-agents-grader:0.2.0` 3.91 GB, `ge-verifier:0.1.0` 1.17 GB all present locally | `docker images` |
| A stale `apex-agents-env:0.1.0` (21.3 GB) is also present | `docker images` |
| Disk: 2.6 TiB free; `.ge-data` is 71 GB | `df -h`, `du -sh` |
| Postgres up on 5432: 294 tasks, 8 trials, 16 trial_rewards, 1 job_submission, 2 environment_images, 294 gate rows with **0** nop/oracle set and **0** passed | `psql` |
| **No `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` anywhere** — not in env, no repo `.env`, `~/.claude/.env` has only `ELEVENLABS_API_KEY` | `env`, `ls`, `rg` |
| **All 480 apex tasks are LLM-judged.** 480 `tasks/*/tests/*/rubric.toml`, each with `[judge] judge = "openai/gpt-5-mini"`. **Zero programmatic dimensions in the corpus.** | `ls */tests/*/rubric.toml \| wc -l`, `cat` |
| **No apex trial has ever completed on this machine.** The only real job dir (`jobs/2026-08-17__13-56-39`) is a `nop` run on `world425-jrf-01`, SIGTERM'd during `docker compose build` inside `_start_agent_environment`, recorded as `CancelledError`, `finished_at: null` | `result.json`, `exception.txt`, `trial.log` |

---

## 011 — Prove `ng task init/validate/run/grade` against real Harbor

### 1. Blocking questions

**Q1. `[ng]` vs `[ge]` is a live bug, not a future migration event — which side moves?**
The README calls this "harmless today". Verified it is not harmless:

- `cli/src/ng_cli/_profile.py:94` writes `[ng]` into `task.toml`; `check_profile` (`:321-332`) reads `[ng]`.
- `services/api/src/ge_api/services/bundles.py:71` sets `PROFILE_TABLE = "ge"` and `:250` reads
  `raw.get(PROFILE_TABLE)`.

So a bundle scaffolded by `ng task init` and ingested by our own server records
`profile_version = NULL`, which `db/tables/tasks.py:127` documents as meaning "plain Harbor".
The profile is silently dropped. `cli/example/demo-sheet/task.toml` carries `[ng]` and would
ingest as an unprofiled task today.

Options: (a) CLI writes `[ge]` — one-line change, matches the comment at `bundles.py:70` naming
`ge_core.models.task` as the authority; (b) server reads `[ng]` — matches SPEC §3.2, which
declares `[ng] profile_version = "1"` explicitly; (c) parser accepts both, writer emits one.
**Recommend (c) with `[ge]` as the written form**, because 015 ingests a CLI-shaped bundle and
011 owns the writer, so this wave is the cheapest place to fix it. Whichever is chosen must be
recorded in the SPEC — README gap #6 already flags it.

**Q2. Is `outcome` one value for the whole validation, or one per rung?**
The ticket's four §8.4b outcomes are per-rung facts (`nop > 0.0`, `oracle < 1.0`,
`exceptions > 0`), but the acceptance shows a single top-level `{"outcome": "passing", ...}`.
A task can be `nop_positive` **and** `void` on the oracle rung simultaneously. Two shapes:
(a) one `outcome` plus a precedence order (`void > nop_positive > oracle_below_one > passing`),
(b) `{"nop": {...}, "oracle": {...}, "outcome": <rollup>}`.
**Recommend (a) with the precedence written into 009's read model**, since 009 already names a
flat five-value enum (`not_run | nop_positive | oracle_below_one | void | passing`) that the
API, CLI and web all read. Guessing wrong means CLI and server disagree, which is exactly what
the ticket exists to prevent.

### 2. Assumptions I would otherwise make silently

- **I would use `cli/example/demo-sheet` as the harbor-marked test's fixture, not a fresh
  scaffold.** Verified it is already complete and gate-passable: canary GUID in `task.toml`,
  `artifacts = [{ source = "/app/summary.csv" }]` declared at top level, `solution/solve.sh`
  writes exactly that file, `tests/criteria.py` + `tests/Dockerfile`. *If wrong* (the ticket
  really wants the scaffold path exercised), the test has to scaffold **and then edit three
  things**, and it stops being a test of the scaffold.
- **I would assume `--json` suppresses all human-readable output and writes only the JSON
  document to stdout.** *If wrong*, CI parsing breaks on the `_report` colour blocks.
- **I would assume the Harbor version pin is a single constant introduced by 002** and that
  `ng doctor` imports it rather than restating `"0.21.0"`. *If wrong*, there are two pins and
  they drift.
- **I would add `markers` + `addopts = "-m 'not harbor'"` to the root `pyproject.toml`.**
  Verified `[tool.pytest.ini_options]` today has only `testpaths` and `asyncio_mode` — nothing
  deselects a marker, and `harbor` is not a registered marker. *If wrong* (019 owns pytest
  config), 011 and 019 both edit the same block.
- **I would pass `--yes` to `harbor run`.** Verified `harbor run --help` documents `--yes` as
  "Auto-confirm prompts, including host environment access". `_harbor.harbor()`
  (`cli/src/ng_cli/_harbor.py:63`) does not set `stdin`, and `LocalHarborRunner` sets
  `stdin=DEVNULL`. *If wrong*, a prompt hangs or fails a CI run non-obviously.
- **I would surface `main_score`'s raise as its own outcome** (e.g. `ambiguous_score`) rather
  than folding it into `void`, per the ticket's own note. *If wrong*, an authoring gap reads as
  a broken verifier.

### 3. Ticket defects

1. **The acceptance path is wrong.** `ng task init acme/demo --tasks-dir .` creates `./demo`,
   not `./acme/demo` — `main.py:128` computes `tasks_dir / name.split("/")[-1]`. The follow-on
   `ng task validate acme/demo` exits 2 ("is not a directory").
2. **A bare scaffold cannot produce `oracle_reward: 1.0`.** Verified three ways:
   `harbor task init`'s template `solution/solve.sh` is a two-line stub
   (`# Use this file to solve the task.`, no commands); `write_example_criteria`
   (`_profile.py:204`) seeds `rk.file_exists("output.txt")`; and the profile block leaves
   `artifacts = [...]` **commented out** (`_profile.py:120`), so a separate verifier grades an
   empty workspace. The scaffold's honest gate result is `nop 0.0, oracle 0.0` — i.e. outcome
   `oracle_below_one`, not `passing`. Both acceptance blocks assume otherwise.
3. **`uv run pytest cli/tests -q` will not be "fast, no harbor" as written** — no marker
   deselection exists (see assumption above), so the harbor test runs by default.
4. **"must fail (not skip) if `harbor` is on PATH at the wrong version" requires 002's pin**, but
   `depends_on: [009]`. Add 002 to `depends_on`.
5. **Dead code the ticket does not mention:** `main.py:146` deletes `tests/test_outputs.py`, but
   Harbor 0.21.0's template puts that file at `pytest-tests/test_outputs.py`. The cleanup never
   fires. Verified by listing `harbor/cli/template-task`.
6. Accurate as claimed: the void case is rendered `run failed: {exc}` at `main.py:253-257`, and
   `_gate_runs`/`_score_with_agent`/`_gate_quality` are at `:239`/`:268`/`:292`. No correction
   needed there.

### 4. File ownership

Owned: `cli/src/ng_cli/main.py`, `cli/src/ng_cli/_profile.py` (only if Q1 lands on the CLI side),
`cli/tests/test_cli.py`, new `cli/tests/test_harbor_loop.py`, new `cli/tests/conftest.py`
(none exists today).
Read-only dependency: 009's read model in `ge_api`.
**Collision:** root `pyproject.toml` `[tool.pytest.ini_options]` — shared with 019.
**Migration: none.**

---

## 014 — One task through our own queue

### 1. Blocking questions

**Q1. Who owns "materialize a stored task into a runnable directory"?**
This is the missing link and nothing in the repo does it. `JobSubmission.harbor_job_config` is
an opaque Harbor `JobConfig` dict; `harbor run` needs `--path`/`datasets` pointing at a task
tree on disk. `LocalFileStorage.extract_dir(digest, target)` exists
(`packages/ge-core/src/ge_core/adapters/local_storage.py:262`) but **verified nothing calls it
for job launch** — the only extract callers are the upload parser and tests. Meanwhile 005
changes the storage representation underneath it.
Options: (a) 014 adds `materialize_task(session, task_id) -> Path`; (b) 010 adds it (it needs
the identical thing to run a gate job) and 014 consumes it; (c) 014 sidesteps by pointing the
job config at the on-disk corpus path and defers the real thing.
**Recommend (b).** 010 lands first in the dependency graph, needs it unconditionally, and
005 must keep exactly one such function working rather than two.

**Q2. What is the submission entrypoint, and what is it called?**
Verified there is **no job-submission route and no `job-submit` CLI command**.
`services/api/src/ge_api/cli.py` has `dataset` and `job`, and `job` already means "ingest a
finished Harbor job directory" (`_run_job`, `:192`). `routers/` contains bundles, catalog,
health, review, tasks, trials — no jobs router.
Options: (a) `POST /jobs` + thin CLI wrapper; (b) CLI-only subcommand; (c) both, named to avoid
the `job` collision (`submit` vs `job`).
**Recommend (a)**, named `POST /jobs`, because 010's "API endpoint (or CLI subcommand) to
enqueue a gate run" wants the same surface and the ticket already says "or the API route".

**Q3. How is the `SpendRefused` path made reachable?**
`JobService.submit` only checks the ceiling when `submitted_by is not None`
(`service.py:93`), and `NoopCostMeter` left at defaults allows everything (its own docstring
says so). The refusal is real arithmetic on `SpendCeiling.check`, but reaching it needs
`GE_METER__DEFAULT_MAX_JOB_USD` / `GE_METER__DEFAULT_BALANCE_USD` set.
Is the runbook expected to export those (making the refusal demo a config step), or is the
demo a `set_ceiling()` call in a test only? **Recommend the runbook exports them** — the ticket
says "submit with an estimate above the ceiling and confirm `SpendRefused` reaches the caller",
which is an end-to-end claim, not a unit one.

### 2. Assumptions I would otherwise make silently

- **"The in-memory queue" in the task framing is a red herring, and I would not touch
  `InMemoryQueue`.** Verified: the durable queue is the Postgres `job_submissions` table
  (`services/worker/src/ge_worker/store.py`), whose module docstring explicitly rejects
  `InMemoryQueue` as "process-local and not durable". `InMemoryQueue` *is* wired into
  `Services.queue` by `factory.py:80`, but the worker never reads `services.queue` — verified
  by grep; the only reference outside the factory is a test passing `queue=real.queue` through.
  *If this assumption is wrong*, the ticket gets spent hardening an object nothing uses.
- **The durability guarantee actually claimed is: at-least-once delivery, lease-based recovery,
  and adopt-don't-relaunch across restart.** Not exactly-once — `store.py:24-26` states this
  outright and points at idempotent ingest as the compensator. *If someone reads "durable" as
  exactly-once*, the restart test gets written to assert something the design does not promise.
- **A non-tautological restart test kills the OS process, not a simulated one.** Verified the
  existing tests simulate: `test_a_running_job_is_adopted_not_relaunched` (`:286`) nulls the
  lease token by hand and asserts `len(runner.submissions) == 1` against a `FakeRunner`. The
  real version must `kill -9` the worker (never the `harbor` child, which runs
  `start_new_session=True`), restart, and assert the **PID in `handle.json` and
  `job_submissions.external_ref` are byte-identical across the restart** and that exactly one
  `<work_dir>/<job_id>/jobs/<job_id>` directory exists. Asserting "the job completed" is the
  tautology to avoid. *If wrong*, the ticket adds a fourth simulated test and proves nothing new.
- **I would put the runbook at `.notes/runbooks/worker-loop.md`.** The ticket says `notes/`;
  the repo has `.notes/`. *If wrong*, a new top-level directory appears.
- **I would use `cli/example/demo-sheet` as the "one small ingested task"** — it is the only
  complete non-apex task in the repo and its verifier image (`ge-verifier:0.1.0`) is present.
  *If wrong* (they want a real apex task here), 014 inherits 015's 20 GB problem a ticket early.

### 3. Ticket defects

1. **`test_resume_after_restart_does_not_relaunch` is named as if new; two close equivalents
   already exist** — `test_a_running_job_is_adopted_not_relaunched` (`test_durability.py:286`)
   and `test_resume_finds_the_handle_in_the_database_not_in_memory` (`:317`). `:286` already
   asserts no second launch. The ticket's added value is *real process death*, not the name.
   Either rename the requirement or say explicitly that the new test is the OS-level one.
2. **`uv run python -m ge_api.cli job-submit --task <id> --agent nop` does not exist** and
   collides with the existing `job` subcommand's meaning. See Q2.
3. **The acceptance psql references `trials.job_id`** — confirm that column exists before
   relying on it; the ticket does not cite it and I did not verify it.
4. **`notes/` vs `.notes/`** (see assumptions).
5. **`depends_on: [010, 013]` is arguably wrong on 013.** 013's stated premise is that
   `datasets/data/harbor/jobs/` "holds several job directories". Verified it holds **three**,
   two of which contain only `job.log`, and the third holds a single **cancelled** trial. 014's
   real prerequisite is 010 (for materialization, per Q1) and 005 (for the storage shape it
   materializes from). Raised again under 015.

### 4. File ownership

Owned: `services/worker/tests/test_durability.py` (new OS-level restart test),
`.notes/runbooks/*` (new), new `services/api/src/ge_api/routers/jobs.py` and its registration
in `routers/__init__.py` / app factory.
**Collision:** `services/api/src/ge_api/cli.py` — three-way with 006/013 (`dataset`, `job`) and
012 (`image check`).
**Migration: none expected.** If `credential_source` (013) slips into this ticket it becomes
one; keep it in 013.

---

## 015 — P0 exit: one apex task ingested, run, graded, in Postgres

This is the wave's finish line, so the questions are correspondingly sharp.

### 1. Blocking questions

**Q1. What model grades the task, and whose credentials pay for it? (highest stakes in the
cluster.)**
Verified facts that make this unavoidable:
- Every apex task is judged. 480 of 480 have `tests/<dim>/rubric.toml` with
  `[judge] judge = "openai/gpt-5-mini"`, `timeout = 900`, grading
  `files = ["/app/evidence/evidence.md"]`.
- **There are no programmatic dimensions in the corpus.** `tests/reward.toml` defines one
  `[[reward]] name = "reward"` with `aggregation = "threshold", threshold = 1.0` over the
  judge's binary criteria; the second dimension (`mean_score`) is the judge's own directory.
- **The nop rung is free and needs no credential.** `tests/test.sh` has a deterministic
  no-output guard: if `manifest.json` shows no answer file and no changed files it writes
  `{"mean_score": 0.0, "reward": 0.0}` and exits 0 **without invoking the judge**.
- **The oracle rung cannot avoid the judge.** `solution/solve.sh` writes the gold answer to
  `/app/answer.md`, so the manifest is non-empty and rewardkit runs. `oracle_reward = 1.0`
  therefore requires a working judge credential.
- No such credential exists in this environment (see the facts table).

Options: (a) `OPENAI_API_KEY` with the rubric's own `gpt-5-mini` — cheapest working model per
the rubric's comment ($0.25/M in, 272k context), one call, 8 criteria, order of cents per
trial; (b) `REWARDKIT_JUDGE=codex` + `CODEX_AUTH_JSON_B64` on a ChatGPT subscription — no API
key, already threaded through `[verifier.env]`; (c) `REWARDKIT_JUDGE=claude-code` +
`CLAUDE_CODE_OAUTH_TOKEN`.
**Recommend (a).** The agent-judge paths (b)/(c) are exactly where the codex-sandbox blind-judge
failure lives — the failure mode 016 exists to fix — and you do not want an unfixed failure
mode inside your exit criterion. Note the rubric's verified-broken list: `gpt-4.1` and `gpt-4o`
fail because rewardkit always sends `reasoning_effort`.

**Q2. Is "a real agent and model, not `nop`" actually the exit criterion, or a tightening of the
spec?**
SPEC §9 says: *"a converted task clears nop/oracle, runs under a **stock Harbor agent** with
apps in-container and a separate verifier, and grades through rewardkit."* `oracle` is a stock
Harbor agent (verified in `harbor run --help`'s agent list, alongside `nop`). The ticket's
"with a real agent and model, not `nop`" adds a model-spend requirement the spec does not state.
Options: (a) exit on the oracle rung — deterministic, one judge call, no agent-model spend;
(b) exit on a real coding agent (`claude-code`/`codex`) with subscription auth;
(c) both — oracle is the pass/fail exit, one real-agent trial is recorded as an observation.
**Recommend (c), with (a) as the binding criterion.** A real agent runs against
`[agent] timeout_sec = 3600` with nine stdio MCP servers on a 20.8 GB image; it is the single
largest schedule risk in the wave, and its failure would say nothing about whether our platform
works. Keep the deterministic loop as the finish line and the real-agent trial as evidence.

**Q3. Which task, and is it still current after 003/006?**
Recommend `apex-agents/cw134-aditi-01`: `environment/` is 24 MB (corpus range verified: 0 B →
2.0 GB), 8 rubric criteria, `expected_output = "message_in_console"` with a gold answer
`solve.sh` deposits directly at `/app/answer.md`, and `artifacts = ["/tmp/apex_final.tar.gz"]`
(a single archive, so nothing can fail artifact collection). Blocking only in that its digest
changes under 003 — the PR must name the digest **after** 003 lands, not before.

**Q4. Does the judge credential reach the container through the worker's own environment?**
`LocalHarborRunner._child_env` copies `os.environ` wholesale (`local_runner.py:88`) and
`task.toml` `[verifier.env]` interpolates `${OPENAI_API_KEY:-}`. So exporting the key before
starting the worker should suffice. Confirm this is the intended path rather than
`JobSpec.extra_env` / `litellm_key` (which `_child_env` maps onto `OPENAI_API_KEY` at `:94` —
note that a set `litellm_key` would **override** the judge key). That override is a real
footgun worth a line in the ticket.

### 2. Assumptions I would otherwise make silently

- **Wall clock is genuinely unknown, and I would budget 2 hours for the first oracle run.**
  Verified no apex trial has ever completed here; the one attempt was killed during
  `docker compose build`. The cost components are: verifier image build FROM
  `apex-agents-grader:0.2.0` (`build_timeout_sec = 900`), env container start plus
  `environment/` upload plus the `apex-stage` healthcheck barrier (`retries = 120` ×
  `interval_sec = 5` → up to 10 min of legitimate staging), `[verifier] timeout_sec = 1800`,
  and one judge call at `timeout = 900`. My estimate for a 24 MB world with images already
  local: **15–40 minutes for the oracle rung, budget 2 h**. *If this is materially wrong*, 015
  is a multi-day ticket rather than an L.
- **I would run `harbor run` with `--yes`.** The one recorded attempt died at
  `docker compose build`; `--yes` auto-confirms host-environment-access prompts. *If wrong*,
  a non-interactive run can stall behind a prompt with `stdin=DEVNULL`.
- **I would leave `no-network` off** per §5.3a and the ticket's own "Not in". Confirmed the
  apex task.toml already sets `network_mode = "public"` on both environment and verifier,
  with a comment explaining that any other mode starts an egress-control sidecar.
- **I would delete `apex-agents-env:0.1.0` (21.3 GB) only after 012 records provenance**, not
  as part of 015. *If wrong*, 012 loses the ability to distinguish which image was certified.
- **I would treat `trial_rewards` having exactly two rows (`mean_score`, `reward`) as correct**,
  not as an ingest gap. Both come from one judge call. *If wrong*, someone hunts a phantom
  missing dimension.

### 3. Ticket defects

1. **`depends_on` is missing 009 and 010.** The acceptance SQL selects `g.nop_exceptions` and
   `g.oracle_exceptions`, which 009 adds, and the scope says "Gate it server-side (010)".
   Current value is `[006, 012, 013, 014]`.
2. **The acceptance SQL cannot demonstrate its own key claim.** It requires the trial come
   "from a trial our worker launched (`job_submissions.kind = 'harbor_run'` with our `job_id`,
   not an imported directory)" but never joins `job_submissions`. Needs
   `join job_submissions s on s.job_id = t.job_id` — and `trials.job_id` should be confirmed
   to exist first.
3. **The `depends_on: [013]` link rests on a premise that does not hold.** 013 claims
   `datasets/data/harbor/jobs/` "holds several job directories". Verified: three directories,
   two containing only `job.log`, and one containing a single **cancelled** trial
   (`CancelledError`, no reward). There is exactly **one** trial `result.json` on disk and it
   is an errored one, so 013's acceptance ("counts must exceed today's 8 and 16 and match the
   number of `result.json` documents on disk") cannot be satisfied from that tree.
   **Escalate to the 013 owner** — 015 sits directly downstream.
4. **"the `task.toml` excerpt showing `[verifier] environment_mode = "separate"`"** — verified
   present and correct in the apex bundle, along with the `[[verifier.collect]]` hook pointing
   at `/usr/local/bin/apex-collect`. No defect; noting it so nobody re-checks.
5. **Minor:** the ticket says the images are "unpushed"; true, and there is also a stale
   `:0.1.0` tag locally that 012's provenance record needs to disambiguate.

### 4. File ownership

Mostly evidence rather than code. Expect: `.notes/` runbook + PR body, and possibly
`services/api/src/ge_api/cli.py` if the enqueue command lands here rather than in 014
(**collision** — it should not).
**Migration: none.** 009, 010, 012 and 013 carry every schema change 015 reads.

---

## 016 — Harden judge failures

### 1. Blocking questions

**Q1. Where does the retry physically live? `ge-criteria` cannot host it.** (highest stakes in
this ticket.)
Verified: `packages/ge-criteria/src/ge_criteria/` contains `spreadsheet.py`, `documents.py`,
`database.py`, `structured.py`, `images.py`, `_compare.py`, `_sheets.py`, `_missing.py` and
`__init__.py` — **zero judge code**, zero references to `judge`, `litellm`, `retry` or
`backoff`. It is a criteria library that registers `rk.*` callables into rewardkit's factory,
and a criterion returns only `bool`/`float` (the ticket's own note says so).
The judge call is `rewardkit/judges.py:408` (`await litellm.acompletion(...)`), wrapped by a
single `except litellm.Timeout` at `:423`. Confirmed by reading the installed source at
`.venv/lib/python3.13/site-packages/rewardkit/judges.py`.
Options: (a) a small hardening module the verifier image imports, patching
`rewardkit.judges` at import time; (b) fork rewardkit and pin the fork in
`images/verifier/Dockerfile`; (c) wrap coarsely in the image's `test.sh` by re-invoking
`rewardkit` (re-runs every dimension, and cannot tell a judge error from any other failure);
(d) upstream PR to Harbor and pin the release.
**Recommend (a) now, (d) in parallel** — a `ge_verifier.judge_hardening` module (new package,
or a clearly-marked module inside `ge-criteria`) installed into the image, plus the upstream PR
the ticket already asks you to decide about. **This cannot be guessed**: it determines whether
the deliverable is a new package, a Dockerfile change, or a fork.

**Q2. What distinguishes a transient judge API error from a genuine 0.0 — and where is that
decided?** Three different signals living in three different places, and they must not be
conflated:
- **Transient vs terminal API error** — decidable only *inside* the judge call, where the
  exception type is still visible (`judges.py`). Everything downstream sees numbers.
- **Blind judge** (all criteria 0.0 with read-failure reasoning) — decidable only *after*
  scoring, over the reasoning text in `reward-details.json`. `apex_finalize.py` (129 lines)
  does exactly this: a `blind` pattern list (`"sandbox failed"`, `"could not be read"`,
  `"could not read"`, permission-denied), gated on the whole set being 0.0, with an explicit
  comment that a judge explaining *one* zero is legitimate.
- **Void trial** (no reward file at all) — already the worker/ingest boundary plus 009's
  exception columns.
**Recommend: classify in the verifier image, transport downstream.** Ingest sees no reasoning
text and no exception types; if it re-derives the classification it will get it wrong. The gate
should read a field, not infer one.

**Q3. How does an "errored dimension" reach `trial_rewards`, and does 016 own a migration?**
`trial_rewards` is `(trial_id, dimension, value)` today
(`services/api/src/ge_api/db/tables/harbor.py:238`). Options: nullable `value` plus a
`status` column with a check constraint that exactly one is set; a sentinel dimension name
(rejected — unqueryable); or a sibling `trial_reward_errors` table.
**Recommend nullable `value` + `status`.** Either way **this is a schema change**, and the
definition of done says a finding needing an unplanned schema change is a follow-up, not an
in-ticket fix — so confirm explicitly that 016 owns a migration. The ticket's hedge
("or an adjacent column") leaves this undecided.

**Q4. Should the existing timeout path also become errored-not-zero?**
Verified `judges.py:423-429`: on `litellm.Timeout` rewardkit returns `_timeout_scores(...)` —
**0.0 for the affected criteria**, with a warning reading "recording affected criteria as 0.0".
That is precisely "a grading failure wearing the costume of a real zero", the thing the ticket
objects to elsewhere — but the ticket treats timeout as already handled and only asks to widen
the *retry* set. **Recommend explicitly folding timeout into the errored path.** If it is not
stated, it will be missed and the ticket will ship a hardening that still records silent zeros.

### 2. Assumptions I would otherwise make silently

- **I would assume "the platform verifier image" means `images/verifier/Dockerfile`
  (`ge-verifier:0.1.0`), not `apex-agents-grader:0.2.0`.** *If that is wrong, 016 hardens an
  image that 015 never touches.* Verified the apex tasks build their verifier
  `FROM apex-agents-grader:0.2.0` via each task's own `tests/Dockerfile`, and that image is
  built out-of-repo by `datasets/data/harbor/apex-agents/build.sh --grader`. The apex harness
  already carries its own blind-judge guard; the platform image carries none. So today the two
  images have *different* judge-failure behaviour, and the ticket does not say which one the
  exit criterion depends on. **This is the assumption most worth confirming.**
- **I would record `attempts` in `reward-details.json`, not `reward.json`.** Harbor parses
  `reward.json` as a dimension→number map (`_harbor.read_reward` filters to numerics), so a
  non-numeric key there is at best ignored. *If wrong*, the attempt count is silently dropped.
- **I would write the unit tests against a stubbed judge with no network**, so `-k judge` runs
  in the default suite rather than behind a marker. *If wrong*, the tests need credentials and
  stop running in CI.
- **I would implement "excluded from metrics rather than averaged in as a zero" in our own
  queries, not in rewardkit aggregation** — the ticket's "Not in" forbids touching rewardkit's
  aggregation modes. *If wrong*, the fix lands in the one place the ticket rules out.
- **I would lift the blind-judge patterns verbatim from `apex_finalize.py`** including its
  all-zero gate, rather than re-deriving them. *If wrong*, we get a subtly different pattern
  list and the apex corpus and the platform disagree about the same trial.

### 3. Ticket defects

1. **The docker acceptance mounts one directory too high.**
   `-v $PWD/images/verifier/example:/tests` puts the criteria at `/tests/tests/...`; the image's
   `CMD` is `rewardkit /tests`. Verified the tree is
   `images/verifier/example/tests/{reward.toml,test.sh,formatting/style.py,correctness/values.py}`.
   Should be `-v $PWD/images/verifier/example/tests:/tests`.
2. **That same acceptance is vacuous today.** The example has **no judged dimension** — two
   programmatic directories and a `weighted_mean` aggregate in `reward.toml`. "writes a
   `reward.json` for the programmatic dimensions even when the judge credential is absent"
   passes trivially because there is no judge to fail. The example must gain a judge rubric as
   part of this ticket.
3. **`test_terminal_judge_error_does_not_void_programmatic_dimensions` cannot assert what it
   says.** `RewardFileNotFoundError` is raised by **Harbor**, not by rewardkit, so a
   `packages/ge-criteria` unit test never observes it. Reword to "a reward file is written
   containing the programmatic dimensions".
4. **`uv run pytest packages/ge-criteria/tests -q -k judge` presumes the code lands in
   ge-criteria**, which Q1 may overturn. The acceptance path is contingent on an undecided
   design question.
5. **The premise about apex is right but incomplete for the platform.** The ticket says
   "programmatic dimensions must still produce their reward files" — verified there are **no
   programmatic dimensions anywhere in the apex corpus** (480/480 are judge-only). So this
   property is only testable on synthetic/platform tasks, never on the corpus that motivated it.
   Worth stating so nobody tries to demonstrate it on an apex task.
6. **Sequencing:** `depends_on: [015]` puts 016 last, but if 015 uses the platform verifier
   path rather than the apex grader, 016's fix is a *prerequisite* for 015 grading reliably.
   Resolve alongside the Q1 assumption above.

### 4. File ownership

Owned: `images/verifier/Dockerfile`, `images/verifier/example/tests/**` (new judged dimension),
and a new judge-hardening module — location decided by Q1
(`packages/ge-criteria/src/ge_criteria/judge_hardening.py` **or** a new `packages/ge-verifier`),
plus its tests.
Downstream: `services/api/src/ge_api/db/tables/harbor.py` (`TrialReward`, `:238`) and
`services/api/src/ge_api/services/results.py:314` (`_ingest_rewards`).
**Collision:** `services/api/src/ge_api/services/results.py` — shared with 013.
**Migration: yes** — `trial_rewards` gains an errored representation (Q3).

---

## Cross-ticket collisions this cluster introduces

| File | Tickets |
|---|---|
| root `pyproject.toml` `[tool.pytest.ini_options]` | 011 (harbor marker + addopts), 019 (suite/CI) |
| `services/api/src/ge_api/cli.py` | 014 (submit), 006 + 013 (dataset/job), 012 (image check) |
| `services/api/src/ge_api/services/results.py` | 013 (backfill), 016 (errored dimension) |
| "materialize a task by id" — new function, no home yet | 010 (gate runs), 014 (job launch), 005 (storage shape) |
