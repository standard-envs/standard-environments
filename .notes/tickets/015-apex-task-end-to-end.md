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
