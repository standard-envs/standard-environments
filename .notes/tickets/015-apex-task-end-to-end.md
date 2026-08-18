---
id: 015
title: P0 exit — one apex task ingested, run on our worker, graded, landing in Postgres
spec: "§9 P0 exit criterion, §5.3a, D9, §8.6"
depends_on: [006, 012, 013, 014]
estimate: L
---

## Context
This is the wave's exit criterion, stated in §9: "a converted task clears nop/oracle, runs
under a stock Harbor agent with apps in-container and a separate verifier, and grades
through rewardkit." Everything before this ticket is a precondition. Doing it on a real apex
task — 20.6 GB shared image, staged `environment/` data, nine MCP servers in the agent
container, a separately built grader image — is what distinguishes a working platform from a
working hello-world.

## Scope
In:
- Pick one apex task and record why (small staged data, deterministic rubric, judge cost
  bounded). State the chosen `org/name` and digest in the PR.
- Gate it server-side (010): nop 0.0, oracle 1.0, exceptions 0, persisted to
  `validity_gate_results`.
- Run it through our worker (014) with a real agent and model, not `nop`.
- Ingest the result: a `trials` row with its `harbor_payload`, `trial_rewards` per reward
  dimension, cost attribution, and the trial resolving to the task by digest.
- Capture the two topology facts the spike demands: the agent's shell tools read files the
  in-container MCP servers wrote, and the verifier ran in a separate container seeing only
  the collected artifact.
- Document what it cost (wall clock, tokens, USD) — this is the first honest data point for
  §5.5 estimates.

Not in:
- Running all 480. One task proven end to end is the exit criterion; a sweep is P1.
- `no-network` on the verifier — unsupported on local Docker (§5.3a); note it and validate
  on GKE later.

## Acceptance
```
psql -U ge -d ge -c "
  select k.org||'/'||k.name as task, g.nop_reward, g.oracle_reward, g.nop_exceptions,
         g.oracle_exceptions, t.trial_name, r.dimension, r.value
  from tasks k
  join validity_gate_results g on g.task_id = k.task_id
  join trials t on t.task_digest = k.digest
  join trial_rewards r on r.trial_id = t.trial_id
  where k.org = 'apex-agents' and k.name = '<chosen>'"
```
returns the gate row as `0 | 1 | 0 | 0` and at least one trial with at least one reward
dimension — from a trial our worker launched (`job_submissions.kind = 'harbor_run'` with our
`job_id`, not an imported directory).

The PR must attach: the `task.toml` excerpt showing `[verifier] environment_mode =
"separate"` and the `[[verifier.collect]]` hook, the trial's `reward.json` and
`reward-details.json`, and the wall-clock/cost line.

## Notes
- Images are local already: `apex-agents-env:0.2.0` (20.7 GB) and `apex-agents-grader:0.2.0`
  (3.9 GB). Both are unpushed — 012's provenance record and the stored build context are
  what make the package portable at all (§5.3e).
- Apex tasks build the verifier image from their own `tests/` directory (no
  `[verifier.environment] docker_image`), so `tests/Dockerfile` must bake `/tests/test.sh`
  into the image — `tests/` is not uploaded at runtime in separate mode (§5.3a).
- The corpus harness (`tests/test.sh`, `tests/.lib/apex_finalize.py`) was edited on
  2026-08-17 to write a permissive codex sandbox policy and to detect a "blind judge"
  returning all-zero scores. Judge behaviour is therefore version-sensitive; note which
  harness version the run used (see 003).
- Judge calls need a real API key. §5.3a records that no LLM judge inference has ever run
  here — expect first-run surprises in prompt construction and structured-output conformance,
  and see 016 for the failure handling.

## Review

**Acceptance met, on a real apex task, with one amendment already made by 010.**
Four steps ran for real against `apex-agents/cw134-aditi-01-t015` — a fork of
corpus task `cw134-aditi-01` — with nothing stubbed and no fixture substituted
for the expensive half:

| step | result | wall clock | judge called |
|---|---|---|---|
| clone (fork) | new task version, private, 1 new blob out of 118 | 1.5s | no |
| gate rung 1, `nop` | **0.0**, 0 exceptions | 26s | no (free) |
| gate rung 2, `oracle` | **1.0**, 0 exceptions, 8/8 criteria | 47s | yes, codex OAuth |
| real trial, `claude-code` / `claude-sonnet-5` | **reward 0.0, mean_score 0.667**, 0 exceptions | 1m 38s | yes, codex OAuth |

The ticket's acceptance query, verbatim, with the chosen task substituted:

```
$ psql -U ge -d ge -c "
  select k.org||'/'||k.name as task, g.nop_reward, g.oracle_reward, g.nop_exceptions,
         g.oracle_exceptions, t.trial_name, r.dimension, r.value
  from tasks k
  join validity_gate_results g on g.task_id = k.task_id
  join trials t on t.task_digest = k.digest
  join trial_rewards r on r.trial_id = t.trial_id
  where k.org = 'apex-agents' and k.name = 'cw134-aditi-01-t015'"

              task               | nop_reward | oracle_reward | nop_exceptions | oracle_exceptions |                trial_name                 | dimension  | value
---------------------------------+------------+---------------+----------------+-------------------+-------------------------------------------+------------+--------
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__rPThpYf | mean_score |      0
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__rPThpYf | reward     |      0
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__Hn8SRKd | mean_score |      1
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__Hn8SRKd | reward     |      1
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__aFmEC4J | mean_score | 0.6667
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__aFmEC4J | reward     |      0
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__a8o56DW | mean_score | 0.6667
 apex-agents/cw134-aditi-01-t015 |          0 |             1 |              0 |                 0 | sha256-15bb66969ee977c3aef7c8ff3__a8o56DW | reward     |      0
```

`0 | 1 | 0 | 0` as required. `passed` is still `f`, for the reason 010 already
amended into its own ticket: `quality_check_passed` is out of scope this wave
and is a conjunct of the generated column. Four of the five checks are live.

### Why this task

`apex-agents/cw134-aditi-01`: 25 MB staged `environment/` (the corpus ranges
0 B to 2.0 GB), 8 binary rubric criteria, one collected artifact, and a
`gold_response_type = "text"` answer the oracle deposits at `/app/answer.md`.
Small enough that collection cannot fail for size, rich enough to be the real
thing — nine MCP servers, a 20.7 GB shared agent image, a separately built
grader image, and a judge call per graded run.

### The clone is a fork, not a copy

There was no fork *operation*: 008 landed `tasks.forked_from_digest`, its
partial index, and the trigger that privatises any row carrying one, and
nothing had ever written the column. Added `ge_api.services.forks` and
`ge-ingest fork`, which is what SPEC 8.4g described:

```
$ uv run ge-ingest fork 9bf36fbb-34c4-43bb-b6b8-303a90a16524 --name cw134-aditi-01-t015
forked            apex-agents/cw134-aditi-01 v1
parent digest     sha256:0bee8533c1334bbbc2a1598ee1f49f8be72a7811d1ec5624c1e12e4270b46b91
fork              apex-agents/cw134-aditi-01-t015 v1 (1f1042fa-94c1-4353-a99b-61748123111f)
fork digest       sha256:6a950931143995bcb450edfc4b65e4bafb39182e530a58980d23d0e4733638f7
archive digest    sha256:15bb66969ee977c3aef7c8ff37aa1b4cfed3e3966a3f727f1a48c59c1514bae5
visibility        private
provenance        benchmark_reference
created           True
```

Three properties, each verified rather than asserted:

* **A fork is a new identity.** `tasks.digest` is UNIQUE and identity is
  content, so a byte-identical copy would collide with its parent — correctly,
  because it *is* its parent. The one field a fork must change is `[task] name`,
  rewritten in place, section-aware (every `[[environment.mcp_servers]]` entry
  has a `name` too) and comment-preserving. The materialised fork differs from
  the materialised parent in exactly one file:

  ```
  $ diff -rq .ge-data/bundles/sha256-a35786a8... .ge-data/bundles/sha256-15bb6696...
  Files .../task.toml and .../task.toml differ
  ```

* **Cloning is nearly free.** Stored layered, the fork's manifest lists 118
  files, of which **117 resolve to blobs the store already held**. One new blob:
  `task.toml`. Forking a 25 MB task costs a manifest and 4 KB.

* **A fork does not widen anything.** Visibility landed `private` from the
  trigger although the parent is `benchmark` (public), and `provenance` was
  carried over as `benchmark_reference` rather than defaulting to
  `contributed` — which would have let a fork of benchmark content become
  listable (SPEC 8.6). Ten tests in `services/api/tests/test_forks.py`, including
  the fork-of-a-fork lineage chain.

### What the OAuth wiring actually required

Three things, two of them ours, one already right in the corpus harness.

**1. `harbor run` has to be told there is nobody at the terminal.** The first
gate rung failed as `harbor exited 1` with nothing in our logs naming a cause.
The cause was a prompt: any task declaring `[verifier.env]` — every apex task,
since that is how judge credentials reach the grader — makes Harbor print the
variable list and ask `Proceed? (Y/n)`. `LocalHarborRunner` starts the child
with stdin on `/dev/null`, so the read hits EOF and Harbor aborts. Fixed by
adding `--yes` to the command line, with `test_the_run_is_non_interactive`
pinning it. This is not skipping a check: Harbor still errors on variables a
task requires and the environment lacks, and the consent the prompt asks for is
the operator's, given when they queued the job into a worker they configured.

**2. The credentials are process environment on the worker, and nothing more.**
`LocalHarborRunner._child_env` already passes `os.environ` through, Harbor's
agent base already reads `os.environ`, and apex's `[verifier.env]` already
interpolates `${CODEX_AUTH_JSON_B64:-}`. So the whole wiring is four exports in
the process that runs the worker:

```
CLAUDE_CODE_OAUTH_TOKEN   from the macOS keychain (`security find-generic-password
                          -s "Claude Code-credentials" -w`, .claudeAiOauth.accessToken)
CLAUDE_FORCE_OAUTH=1      makes harbor's claude_code agent drop ANTHROPIC_API_KEY
CODEX_AUTH_JSON_B64       base64 of ~/.codex/auth.json (auth_mode = chatgpt)
REWARDKIT_JUDGE=codex     the agent judge, since there is no OPENAI_API_KEY here
```

No repo file holds a credential and no value is ever echoed. The verifier
confirms the codex half from inside its own container:

```
$ head -2 .../verifier/test-stdout.txt
[verifier] seeded codex login cache from CODEX_AUTH_JSON_B64
[verifier] wrote permissive codex sandbox policy
```

**3. Nothing needed a metered API key.** R24 holds: both judged runs and the
agent trial went through subscription OAuth. `gpt-4.1`/`gpt-4o` never came up
because the rubric's `openai/gpt-5-mini` default was overridden before it could.

### The model was never reaching Harbor (found here, fixed here)

The first claude-code trial was submitted `--model claude-sonnet-5` and came
back with `agent_info.model_info = null`. `task_job_config` was emitting a
top-level `models: [...]` key; `JobConfig` has `agents`, `datasets`, `tasks`
and **no `models`**, and pydantic drops unknown fields rather than rejecting
them. So every model selection through our queue was a silent no-op that
reported success — the run used whatever the agent's CLI defaults to. On a
platform whose product is "which model scored what", that is the worst possible
class of bug: a confidently wrong row.

The model belongs on `AgentConfig.model_name`, and agents × models expands to
one agent entry per pair, which is exactly what Harbor's own CLI builds from
`-a` and `-m`. After the fix:

```
$ psql -U ge -d ge -t -c "select harbor_job_config from job_submissions where job_id='e43bef36-...'"
 {"tasks": [...], "agents": [{"name": "claude-code", "model_name": "claude-sonnet-5"}], "n_attempts": 1}

$ psql -U ge -d ge -c "select agent_name, model_name, model_provider from trials where trial_id='000b47d3-...'"
 agent_name  |   model_name    | model_provider
-------------+-----------------+----------------
 claude-code | claude-sonnet-5 | anthropic
```

Both trials are kept deliberately. `a72f36fc` is the pre-fix run: its row says
`model_name = null` while its own agent transcript says
`"model":"claude-sonnet-5"` — the CLI default happened to be the model we
wanted, which is precisely how a bug like this survives. `000b47d3` is the
post-fix run, and it is the one 015 claims.

### The trial

`claude-code` 2.1.234 on `claude-sonnet-5`, 1m 38s wall clock, 551,406 input
tokens (510,973 cached), 5,757 output, 0 exceptions, **mean_score 0.667,
reward 0.0**. Reward is 0.0 rather than 0.667 because `reward.toml` applies a
1.0 threshold — APEX's Pass@1 — so anything short of every criterion is a miss.

The 0.667 is a real result, not a harness artifact. Sonnet 5 got all four CAC
averages right and identified UpSkill as the highest-churn competitor; it
missed the three "percentage difference relative to their average" criteria:

```
FAIL w=1.0 States that percentage difference relative to their average between Upskill and TrainIQ ...
FAIL w=1.0 States that percentage difference relative to their average between Upskill and Velocity ...
FAIL w=1.0 States that percentage difference relative to their average between Upskill and Syncore ...
5 of 8 criteria passed, weighted 0.667
```

### The two topology facts, stated exactly

**The verifier ran in its own container and saw only the artifact.** Confirmed:
Harbor ran the collect hook in the agent's container
(`Running collect hook in service 'main': '/usr/local/bin/apex-collect'`),
built a per-task verifier image from `tests/`, and the grader's first act was
`[verifier] unpacking collected world` from a 45,370,973-byte
`/tmp/apex_final.tar.gz`. The rubric, the reference answer, and the judge
credentials existed only in that image.

**The agent's tools and its MCP servers share one filesystem.** Partly
confirmed, and the part that is not, is not. The trajectory shows the agent
reading the staged world through `mcp__filesystem_server__get_directory_tree`
and `mcp__sheets_server__sheets` (5 calls), computing through
`mcp__code_execution_server__code_exec`, and writing `/app/answer.md` with its
shell-side `Write` tool — after which `apex-collect`, a shell command in the
same container, packaged that file into the artifact the grader scored. So a
shell-side write was read by an in-container shell hook, and MCP servers read
files `apex-stage` staged. What did *not* happen in this trial is the spike's
literal sentence — a shell tool reading a file an MCP server wrote — because
the agent never needed to. Recording that as unproven rather than restating the
spike's claim over adjacent evidence.

### Cost

Wall clock, whole ladder: **2m 51s** of Harbor runtime (26s nop + 47s oracle +
1m 38s trial), inside about 9 minutes of operator time including the fork and
two queue round trips. Tokens: 551,406 in / 5,757 out for the agent; the judge's
usage is inside the codex subscription and is not reported back to us.

**USD: nothing was billed.** Harbor's `cost_usd` of $0.482 is token-price
arithmetic over a subscription that does not bill per token — a list-price
estimate of what the same run would have cost on the API, useful for §5.5
sizing and wrong as an invoice. Recorded as-is because it is Harbor's number
and category A is verbatim (SPEC 7.1); read it as an upper bound.

### Not fixed, and why

**An OAuth-paid trial records `credential_source = 'unknown'`.**
`CredentialSource.BYO_OAUTH` exists and is exactly what both of these trials
are, but the submit path has no way to say so: `_credential_source` infers only
`platform` (a LiteLLM key was present) or `unknown`, and `job_submissions` has
no column to carry the declaration from submit to ingest. So the correct value
is knowable at submission and unrepresentable at storage. That is a column plus
a threading change through a file 014 currently owns, and it is 103's subject
(credential source eligibility). The failure is in the safe direction — R24's
tiers make `unknown` ineligible for delivery — so it under-claims rather than
over-claims. Left as it stands and raised here; see 103.

**`no-network` on the verifier** was not attempted, as the ticket says: it is
unsupported on local Docker (§5.3a). `network_mode = "public"` throughout, and
the judge needs egress anyway.

### Where the evidence is

* Fork: task_id `1f1042fa-94c1-4353-a99b-61748123111f`, digest
  `sha256:6a950931...`, archive `sha256:15bb6696...`
* Gate jobs: nop `3366270b-12d1-4707-98b9-0a6563cd73ba`, oracle
  `3eea0132-a31c-4a4f-a27b-b3c24c046e0e` (`kind = validity_gate`)
* Trial job: `e43bef36-6595-473c-b77a-0c959fbea5da` (`kind = harbor_run`)
* Trial rows: `000b47d3-08d6-4288-9c28-232065a5758c` (post-fix, the one 015
  claims), `a72f36fc-721e-4d42-9069-0e92d941b52e` (pre-fix), plus
  `1a582c4b-...` (oracle) and `b79eaa00-...` (nop)
* Trajectory (ATIF-v1.7), the file a UI would read:
  `.ge-data/runs/e43bef36-6595-473c-b77a-0c959fbea5da/jobs/e43bef36-6595-473c-b77a-0c959fbea5da/sha256-15bb66969ee977c3aef7c8ff3__a8o56DW/agent/trajectory.json`
* Beside it in the same trial directory: `result.json`, `trial.log`,
  `verifier/reward.json`, `verifier/reward-details.json` (8 criteria with the
  judge's reasoning), `artifacts/tmp/apex_final.tar.gz` (45 MB)

### Gate

`make check` **green on this agent's own database** (`ge_test_015`, per rule 10)
at 22:19, with every 015 change in the tree: `All checks passed!`, 760 python
passed / 8 deselected, 148 web passed across 9 files.

**Corrected attribution.** That commit's note blamed 75 failures on 101's
`job_submissions.credential_id` column arriving without its migration. That was
wrong, and the wrongness is the interesting part: 101's migration
(`20260818_0800_101_user_credentials`) is present and complete. My *own*
`ge_test_015` was sitting at an alembic revision predating it, so the schema
lacked a column the models had — and the failure named someone else's ticket
with total confidence. `dropdb && createdb ge_test_015` fixed all 75. Rule 10's
corollary says re-run in isolation before attributing a red test to a change; it
did not cover this, because the isolated database is the thing that went stale.
Now it does — the principal amended rules 2 and 10 after this was reported
(`886603d`).

It then bit twice more in the same session, because `20260818_0800_101_user_credentials`
was edited **in place** after being applied: alembic never re-runs a revision it
has stamped, so each edit left every already-migrated database silently missing
whatever the edit added, and the symptom each time was a confident
`UndefinedColumnError` naming a migration that is correct. `dropdb && createdb`
is the fix; a follow-up revision rather than an in-place edit is the prevention.
t014 hit the identical thing independently.

**Committed `HEAD` is green; only the working tree goes red.** That distinction
was missing from this section and it matters, because a shared checkout is red
for reasons that have nothing to do with what is committed. Verified at 015's
own HEAD (`a9d1740`) in a throwaway `git worktree --detach` on a freshly created
database, so no other agent's in-flight edits were in scope: **863 passed, 5
skipped, 8 deselected, 0 failed**. t014 measured the same thing independently at
`68f614d` and got the same number. The red runs reported below and in the
commit notes came from running the suite against a working tree while 101 was
mid-rename (`select_credential_for_agents` → `select_credentials_for_job`,
imported by `gate.py`, `jobs.py` and `cli.py`), which breaks collection for
anything importing the CLI. Neither state is a defect in what landed; the
lesson is that in a shared checkout, `make check` measures the tree, and only a
worktree at a commit measures the commit.

On the hardened tree at the time of writing: `make check` exits 0 —
`All checks passed!`, **854 python passed / 8 deselected, 411 web passed**. The
python suite was also run twice on its own, in random order and under
`-p no:randomly`, with 848 passed and 0 failed both times (the tree gained tests
between those runs and the final gate).
A separate red run of 16 failures did not reproduce twice and came from running
the suite while three other agents were mid-write in the same checkout — worth
knowing as a property of the shared tree rather than of any test.

Two rounds of `ruff format --check` failures on other tickets' in-flight files
(101's `cli.py` credential parser and `test_credentials.py`, later 020/021's
`main.py`) were unblocked by running `ruff format` on those files: mechanical,
no semantic change, noted here so it is not mistaken for editing another
ticket's code.

### What this commit does and does not carry

The shared tree had three agents in the same files at once. This commit carries
`services/forks.py`, `tests/test_forks.py`, the two `ingest_bundle` arguments in
`services/bundles.py`, the `--yes` hunk in `local_runner.py` with its
regression test, and these notes — staged hunk by hunk rather than file by
file, so nothing of 014's or 101's lands under `015:`.

Two pieces of 015's work are deliberately left to their owners' commits, the
same way 014 carried the `task_job_config` fix 015 found:

* the `task_job_config` model fix and its two tests — already landed as 014's
  `fecfd25`;
* the `ge-ingest fork` CLI wiring (parser, `_run_fork`, dispatch, two imports)
  in `services/api/src/ge_api/cli.py`, which 101 is actively rewriting for the
  credential vault. The service module it calls is committed here; the command
  lands with 101's cli.py.

## Review — the xhigh pass on 015's own diff (rule 6)

Fifteen findings on `20ce19f`. Nine fixed with a test each, four deferred with
a reason, two already resolved by later commits. Nothing was made green by
weakening an assertion; two of the fixes exist *because* an assertion was too
weak to fail.

### Fixed, each with the case that catches it

1. **`ingest_bundle`'s early return discarded the fork's lineage.** A digest
   already in the index returns before the INSERT that applies
   `forked_from_digest`, `provenance` and the privatising trigger — and fork
   bytes are a pure function of (parent bytes, qualified name), so a repeat by
   *anyone* reproduces the digest and would have received the first forker's
   row, logged as a successful fork. `fork_task` now refuses when
   `result.created` is False.
   `test_forking_the_same_task_twice_is_refused_not_silently_reused`.

2. **Forking into an occupied `(org, name)` superseded the incumbent.** The
   only name guard compared against the *parent's* name, so a fork into an
   unrelated task's identity became its version N+1 and stamped
   `superseded_by_task_id` on it — and because the catalog filters on that
   column, the incumbent would vanish for everyone, including admins, while the
   private fork that replaced it was visible only to the forker. Now refused
   with the occupying task_id in the message.
   `test_a_fork_never_supersedes_a_task_that_already_holds_the_name`.

3. **The rewrite could edit a `name` inside a multi-line string and report
   success.** A line scanner has no TOML string state. Rather than grow a
   parser, the result is now parsed back with `tomllib` and the rewrite is
   refused — with the file restored byte for byte — unless `[task] name` reads
   as what was asked for.
   `test_rewrite_refuses_when_the_name_it_edited_was_not_the_task_name`.

4. **`org` was never validated while `name` was**, which is not half a check:
   `parse_bundle` splits on the first slash, so `--org a/b` landed the fork
   under an org and a name nobody asked for. Whitespace-only names, empty
   names, and `..` also passed. Both halves now match one conservative charset.
   `test_a_fork_identity_is_validated_on_both_halves`, six cases.

5. **A newline in `name` closed the TOML string and injected tables** — a
   `[ge]` block setting `app_slugs`, or a `[verifier.environment]` block naming
   a different judge image. Same charset fix, at the guard rather than the
   writer, which is where it stays fixed if a fork route ever accepts a name
   from a request body. Covered by the same parametrised test.

6. **A trailing comment on a table header defeated the section tracker.**
   `_SECTION` required end-of-line after `]`, so `[task]  # the task table` was
   not a header — leaving the tracker stale and, in the worst ordering,
   renaming the *next* table's key. This corpus comments nearly every table.
   `test_rewrite_recognises_a_header_with_a_trailing_comment`.

7. **CRLF bundles were silently normalised to LF**, changing every line — the
   exact outcome the regex-instead-of-round-trip design exists to prevent, and
   invisible to the guard test because `splitlines` decodes the difference
   away. Now read and written as bytes.
   `test_rewrite_preserves_crlf_bytes`.

8. **The section-awareness tests passed with section-awareness deleted.** The
   fixture puts `[task]` before the MCP servers, so the `not replaced` latch
   alone produced the right answer and the assertion message described an
   outcome the fixture could not produce. Added a bundle that orders an MCP
   server first.
   `test_rewrite_renames_the_task_even_when_another_name_comes_first`.

9. **`test_a_fork_of_a_public_task_is_private` never made the parent public.**
   The setup UPDATE set `benchmark` over a row that was already `benchmark` by
   Python-side default, so the trigger short-circuited on
   `IS NOT DISTINCT FROM` and the assertion passed off the default rather than
   the promotion. The parent is now made public the way public tasks are really
   made — `provenance = benchmark_reference`, derived at INSERT — which keeps
   the test meaningful after the P4 flip to `oidc`.

### Deferred, with reasons

10. **`--yes` removes the only gate on which *present* host environment
    variables a contributor bundle may resolve into its container.** Correct and
    important: Harbor's `missing` check only errors on variables *absent* from
    the host, so the prompt was the only thing standing between a
    contributor-authored `[verifier.env]` key and any variable exported in the
    worker's environment. But the fix is an allowlist in `_child_env`, not a
    prompt nobody can answer — and `_child_env` is now 101's credential-layering
    code. Raised with 101 directly, since the vault is where an allowlist
    belongs. Restoring the prompt is not an option: it fails closed by hanging
    every apex task, which is where 015 started.

11. **The corpus importer still sets `provenance` as a post-insert UPDATE**, so
    the trigger's INSERT-branch derivation of public visibility never fires for
    imported tasks — masked today only because the pre-auth default is already
    `benchmark`, and a real bug the day `identity.backend` becomes `oidc`, when
    the entire teaching corpus would land private. The kwarg this ticket added
    to `ingest_bundle` is exactly the fix, one call site away in `ingest.py` —
    but that is 006's file and its blast radius is a 480-task re-import.
    Flagged for whoever owns the P4 flip.

12. **`fork_task` reads a parent's full bundle with no `visible_to` check.**
    True, and latent: there is no fork route, and the CLI is an operator tool
    where an admin is not a principal boundary. It becomes live the moment
    `POST /tasks/{id}/fork` exists — and the repo's leak canary iterates
    `app.routes`, so it structurally cannot catch a service-layer path. Noted
    for 109 (fork-to-learn), which is where the route lands.

13. **`harbor_content_digest` follows symlinks while both storage writers drop
    them**, so a bundle containing a symlink gets a digest accounting for a file
    its stored manifest lacks. Pre-existing, reachable from the public upload
    endpoint, and outside this diff — the fork path is immune, since its source
    is a materialised tree that contains no symlinks. Recorded rather than
    fixed under a ticket that did not plan it.

### Resolved by later commits

14. **`20ce19f` does not run on its own.** Hunk-staging split a two-part change:
    the commit carries the call site `self._child_env(spec, job_dir)` without
    101's matching signature change, so at that SHA every job submission raises
    `TypeError`. Real and total — the `--yes` fix the commit is built around is
    unreachable there. Fixed on main by `f94fff4` when 101's half landed, and
    the tree has been green since. The lesson is the ticket's, not the
    reviewer's: hunk-level staging keeps a commit *clean* at the cost of making
    it *incomplete*, and in a shared tree those pull against each other.

15. **The `fork` CLI was unreachable at `20ce19f`** — subparser registered, no
    dispatch, no import, so `ge-ingest fork` fell through to `_run_job` and
    raised `AttributeError` on a missing `args.path`. Deliberate at the time
    (the ticket's own note says the wiring lands with 101's cli.py) and now
    landed; verified working against the real corpus task after the hardening
    above:

    ```
    $ uv run ge-ingest fork 9bf36fbb-... --name cw134-aditi-01-t015b
    fork              apex-agents/cw134-aditi-01-t015b v1 (8d4a550d-9739-490f-b827-47c54dd5a75a)
    visibility        private        provenance        benchmark_reference

    $ uv run ge-ingest fork 9bf36fbb-... --name cw134-aditi-01-t015b
    error: apex-agents/cw134-aditi-01-t015b already exists (8d4a550d-...); pick a name nothing holds

    $ uv run ge-ingest fork 9bf36fbb-... --name x --org "a/b"
    error: fork org 'a/b' is not a valid identifier: letters, digits, dot, dash and underscore, ...
    ```

## Re-verified against the credential vault (101), and what it changed

101 landed the vault (`f94fff4`) after 015's run, and it changes the run path in
a way that would have quietly broken it. Re-ran the ladder on current HEAD to
find out rather than assuming, on a second fork
(`apex-agents/cw134-aditi-01-t015b`, task_id `8d4a550d-9739-490f-b827-47c54dd5a75a`),
with a worker started from a shell carrying **no credential environment at all** —
so anything that authenticates did so through the vault.

**The recipe in the section above is now dead, and that is the point.**
`_child_env` subtracts `PROVIDER_ENV_SURFACE` — 12 provider variable names,
including every one 015 exported — from `os.environ` unconditionally, before
anything is layered back. Exporting `CODEX_AUTH_JSON_B64` and
`CLAUDE_CODE_OAUTH_TOKEN` in the worker's shell no longer reaches the child.
That is the correct design (it is what makes "the vault is the only path"
true), and it means the four exports 015 documented are now a *historical*
record of how the first run worked, not instructions. Anyone reproducing this
uses the vault.

### Two defects found by re-running it

**1. `ge-ingest gate` could not be used by anyone the vault is for.**
`enqueue_gate_run` auto-selects a credential when the submitter has exactly one
and raises `CredentialSelectionAmbiguous` when they have more. R24 puts OAuth
first and R27 has users holding both an Anthropic subscription for the agent and
a Codex one for the judge — two credentials, by construction, for the ordinary
setup. `job-submit` has `--credential-id`; `gate` did not, so that user could
not gate anything:

```
$ uv run ge-ingest gate 8d4a550d-… --as-user dev-contributor
CredentialSelectionAmbiguous: more than one stored credential could run this job
  ('claude-code (max) subscription', 'codex auth.json (chatgpt)')
```

**2. …and it reached the operator as a traceback.** Both queueing verbs caught
`SpendRefused` and their own refusal type, and neither caught any credential
failure. Fixed both: `gate` takes `--credential-id`, both verbs catch the four
credential failure classes as one `CREDENTIAL_ERRORS` tuple, and the gate
summary now prints which credential it queued — a gate that ran platform-metered
while the operator believed it was on their subscription is the failure that
line prevents. Five tests in `services/api/tests/test_cli_credentials.py`,
parser-level because what broke was the interface.

```
$ uv run ge-ingest gate 8d4a550d-… --as-user dev-contributor
error: more than one stored credential could run this job (…); name one explicitly with credential_id

$ uv run ge-ingest gate 8d4a550d-… --as-user dev-contributor --credential-id c09a79d6-…
queued gate run   5f22d70d-3998-4361-b7b5-ff52c03c9f70
credential        c09a79d6-8431-454c-8565-72ecdad52c3c
```

### The structural gap: one credential per job, two providers per task

`job_submissions.credential_id` is singular, and the worker resolves exactly one
credential per job. An apex trial needs **two**: the agent authenticates to
Anthropic and the judge authenticates to OpenAI. There is no `extra_env` path
from the queue, so the second one cannot travel. This is not a criticism of the
vault's design — it is the case its schema has not met yet, and 015 is the first
run shaped like it.

### The subtle one: the vault's Codex mapping breaks the judge it is meant to feed

The second vault attempt fixed the selector (`REWARDKIT_JUDGE=codex`, exported
in the worker — a selector, not a secret, and deliberately not in
`PROVIDER_ENV_SURFACE`) and still came back **void**, with a different and much
more interesting cause:

```
[verifier] seeded codex login cache from CODEX_AUTH_JSON     <- the vault's material arrived
[verifier] grading
subprocess.CalledProcessError: Command '['codex', 'login', '--with-access-token']'
    returned non-zero exit status 1
RuntimeError: Reward 'mean_score' failed: ...
```

rewardkit's codex judge (`rewardkit/agents.py`, `ensure_installed`) branches on
one variable. Quoted verbatim from the grader image, and fenced as `text` rather
than `python` on purpose -- `ruff format` reflows python blocks in markdown, and
a reformatted quote is no longer a quote:

```text
access_token = os.environ.get("CODEX_ACCESS_TOKEN")
api_key = os.environ.get("OPENAI_API_KEY")
if access_token and (not api_key or force_oauth()):
    flag, credential = "--with-access-token", access_token
elif api_key:
    flag, credential = "--with-api-key", api_key
else:
    return                      # <- uses the seeded auth.json cache
```

**`CODEX_ACCESS_TOKEN` being set is what breaks it.** Absent, rewardkit returns
early and uses the `auth.json` login cache the task harness seeded — which is
the documented path for a ChatGPT subscription and the one 015's original run
took. Present, rewardkit runs `codex login --with-access-token`, which
subscription accounts reject: access-token login is Business/Enterprise only,
as the corpus harness's own comment records. The vault sets it, reasoning in
`_codex_access_token`'s docstring that "supplying it when we can read it costs
nothing". On a `chatgpt`-mode credential it costs the entire judge.

Three independent lines of evidence, sharing no code: the original run (no
`CODEX_ACCESS_TOKEN`, oracle 1.0, 8 criteria graded), the vault run (variable
set, `codex login` exit 1, reward file absent), and rewardkit's branch read out
of the grader image itself.

**Not fixed here** — `models/credential.py` is 101's file and the fix is theirs
to make (omit `CODEX_ACCESS_TOKEN` for subscription-mode Codex credentials, or
gate it on `auth_mode`). Reported with the reproduction. The failure is honest
in both directions — a void rung, recorded as `reward_file_missing` with
`oracle_exceptions = 1`, never as a 0.0 — which is 009's taxonomy doing exactly
its job on a credential defect it knew nothing about.

### Where that leaves the exit criterion

**Met, on the path that existed when it ran, and reproducible today only by
that path.** The scores in this ticket are real and unchanged: nop 0.0, oracle
1.0 on a codex OAuth judge, one claude-code Sonnet 5 trial at 0.667. What
changed underneath is *how a credential reaches the container*, and on current
HEAD the vault path cannot yet complete an apex ladder for two reasons that are
someone else's to close: one credential per job when an apex trial needs two,
and the Codex mapping above. Both are recorded, neither is worked around, and
nothing in this ticket claims a rung that did not run.
