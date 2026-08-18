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

It is red at the time of this commit, for a reason outside 015 and stated here
rather than worked around. 101's credential-vault work landed a
`job_submissions.credential_id` column on the ORM model without its migration,
so every database-backed test errors at fixture setup with
`UndefinedColumnError: column "credential_id" of relation "job_submissions"
does not exist` — 75 failed, 16 errors, all of them that one cause. Re-run in
isolation per rule 10's corollary, 015's own suites pass: 52 passed across
`test_forks.py`, `test_local_runner.py` and `test_bundles.py`. Two files were
also failing `ruff format --check` (101's `cli.py` credential parser and
`test_credentials.py`); those are formatted in this tree, which is a mechanical
change to another ticket's file and is noted so it is not mistaken for a
rewrite.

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
