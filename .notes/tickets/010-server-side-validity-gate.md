---
id: 010
title: Run the validity gate server-side and persist the result
spec: "§3.4, §8.4b, §5.5, §8.7"
depends_on: [009]
estimate: M
---

## Context
The gate's two load-bearing checks — nop scores 0.0, oracle scores 1.0 — are only ever run
from the contributor's laptop today (`ng task validate`). Server-side, `nop_reward` and
`oracle_reward` are written as NULL by `_write_gate` and nothing ever fills them, so no task
in the index has actually been gated by us and `validity_gate_results.passed` is false for
every row. §3.4 requires a server-side re-run; the review queue is meaningless without it.

## Scope
In:
- A gate job kind the worker can run: given a `task_id`, materialise the bundle, run
  `harbor run -a nop` and `-a oracle` (n=1 each), and write `nop_reward`, `oracle_reward`,
  the exception counts from 009, and `checked_at`.
- Reuse the existing durable job machinery — `JobSubmission` + `store.claim/ack/nack` +
  `LocalHarborRunner`. Do not add a second queue.
- Pre-flight cost check via `CostMeter.check_ceiling`, same as any other job (§5.5). A gate
  run is metered work.
- Idempotent per digest: re-gating an unchanged digest updates the existing row rather than
  creating a second one; a task whose digest changed gets a fresh gate row and never
  inherits the old one.
- An API endpoint (or CLI subcommand) to enqueue a gate run for a task id, and the gate
  outcome exposed on `GET /tasks/{id}` using 009's read model.

Not in:
- The LLM quality check (`harbor check`) — it costs tokens and has its own model choice;
  keep `quality_check_passed` as-is this wave and note it.
- Gating all 480 apex tasks. That is a scale run; 015 gates one for real.

## Acceptance
Pick one small task that is known to pass (the spike probe under `docs/spike/a1` or a
`harbor`-scaffolded hello-world), ingest it, enqueue a gate run, and:
```
psql -U ge -d ge -c "select nop_reward, oracle_reward, nop_exceptions, oracle_exceptions, checked_at, passed from validity_gate_results where task_id = '<id>'"
```
must show `0 | 1 | 0 | 0 | <timestamp> | t` — with `passed` true only once the quality
check is also satisfied, so state explicitly in the PR which of the five checks were live.

```
uv run pytest services/worker/tests/ -q -k gate
```
includes `test_gate_job_writes_rewards_and_is_idempotent` (running it twice leaves one row
with the same values) and `test_void_gate_run_records_exceptions_not_zero` (a runner that
produces no reward file yields `nop_exceptions >= 1`, not `nop_reward = 0.0`).

## Notes
- Worker service: `services/worker/src/ge_worker/service.py` (`submit`, `claim_and_launch`,
  `poll`, `resume`). Queue store: `services/worker/src/ge_worker/store.py`.
- Runner port and local adapter: `packages/ge-core/src/ge_core/ports/runner.py`,
  `packages/ge-core/src/ge_core/adapters/local_runner.py`.
- The CLI already does exactly these two runs and reads the reward —
  `cli/src/ng_cli/main.py:239` (`_gate_runs`) and `:268` (`_score_with_agent`) — so the
  scoring logic is prior art to lift, not to invent. Keep one definition of "the main score"
  (`ng_cli/_harbor.main_score`) rather than a second one server-side.
- Apex tasks need the 20.6 GB `apex-agents-env:0.2.0` image present; a gate run against one
  of those is 015's problem, not this ticket's.
