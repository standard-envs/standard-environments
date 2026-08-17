---
id: 211
title: Benchmark runs and the leaderboard — publish results without publishing the pool
spec: "§8.3 (runner), VISION_RFC §6, §8.7, §5.5, §8.4a"
depends_on: [210, 014]
estimate: M
---

## Context
§8.3's runner "executes a model × suite matrix via `runs`; publishes leaderboard + per-task
trajectories (public), while task content stays customer-visible-only". VISION_RFC §6 states
the commitment behind it: "we run every benchmark we propose, publish the results and the
trajectories behind them" — the platform's public credibility engine.

The execution half is largely built. `job_submissions` is a durable queue with leases,
retries, and pre-flight cost estimation (`services/api/src/ge_api/db/tables/jobs.py:43`);
`jobs` holds Harbor's `JobResult` minus trial results, with the `n_*` counters and `cost_usd`
verbatim and a deliberate absence of a `pass_at_k` column — Harbor computes it and duplicating
it would let our number drift from theirs (`db/tables/harbor.py:86`). P0's 013 and 014 close
the ingest gaps and prove one task through our own queue.

What is missing is everything suite-shaped above it: nothing turns a suite version plus a
model list into a job matrix, nothing aggregates a leaderboard out of the resulting trials,
and nothing decides what a public visitor may see.

## Scope
In:
- `benchmark_runs` — one row per (suite version × the model set it was run against), holding
  the job ids it fanned out to, the environment, who launched it, and its publication state
  (`draft | published | withdrawn`). A published run is immutable; re-running mints a new one.
- Matrix submission: expand suite version × agents × models into a Harbor `JobConfig` and
  submit through the existing queue. `n_attempts` for pass@k sampling is set on the job config,
  never recomputed here (D11 — Harbor owns pass@k).
- Leaderboard read model derived from `trials` / `trial_rewards`, reporting per model: mean
  reward, per-dimension breakdown, pass@k read out of the job payload, error and **void** trial
  counts kept separate (P0 009's rule — an exception is not a zero), and cost.
- Publication rules, enforced in the query layer:
  - the leaderboard (models, scores, counts, cost) is public;
  - suite composition metadata (task names, domains, counts) is public;
  - task content — instruction, bundle, criteria, oracle — requires entitlement (206);
  - trajectories are **not** public by default. See the gap below.
- A withdrawal path: a published run whose suite is later found defective can be withdrawn
  with a reason, and the leaderboard says so rather than silently changing.
- Pre-flight cost: a suite matrix is the largest job the platform will submit, so the §5.5
  ceiling check (`job_submissions.estimated_usd`) must be exercised on this path, and a run
  over the ceiling is refused before it starts rather than reconciled after.

Not in:
- Suite composition and eligibility (210).
- Failure-mode analysis over benchmark results (§8.4d) and benchmark maintenance sweeps —
  diagnostics production, not this wave.
- The live trajectory viewer (§8.4i / D21) — the streaming surface is its own build.
- Public auth. Until D2's auth decision lands (P3), "public" means unauthenticated read of
  the leaderboard route through the dev-identity seam.

## Spec gap
**"Publish the trajectories" contradicts "the task pool is never public."** §8.3 says
per-task trajectories are public; VISION_RFC §6 says the task pool stays out of public
training data and is customer-visible only. A trajectory contains the instruction verbatim,
the agent's full tool-call stream against the environment, and usually enough of the solution
path to reconstruct the answer — so publishing trajectories publishes the tasks, slowly. The
two sentences cannot both hold as written.

Three resolutions exist and they are not equivalent: publish trajectories only for a rotated-out
suite version; publish redacted trajectories (tool calls without payloads, which destroys most
of their evidential value); or publish trajectories only to entitled labs and keep scores
public. This ticket implements the third as the safe default, gates it behind a per-run flag,
and does **not** silently pick a policy the spec did not choose. This is the wave's most
consequential unresolved question and it should go back to DJB, not be settled in a router.

## Acceptance
```
uv run pytest services/api/tests/test_benchmark_runs.py -q
```
passing, including:
- `test_matrix_expands_suite_times_models_into_job_configs` — asserted against the config
  submitted to the queue, not against a mock.
- `test_pass_at_k_is_read_from_harbor_payload_not_recomputed`.
- `test_void_trials_are_counted_separately_from_zero_scores` — the 009 distinction, surfaced
  on the leaderboard.
- `test_leaderboard_is_readable_without_entitlement`.
- `test_task_content_requires_entitlement_even_for_a_published_run` — an anonymous reader gets
  scores and a 404 on the bundle.
- `test_trajectories_are_not_public_by_default`.
- `test_published_run_is_immutable_and_withdrawal_is_explicit`.
- `test_run_over_cost_ceiling_is_refused_before_submission`.

```
uv run pytest services/worker/tests/ -q
```
still green — the matrix path must reuse the durable queue, not sidestep it.

## Notes
- Durable queue and lease protocol: `db/tables/jobs.py:43` (`JobSubmission`) — claimable
  index at `:57`, `lease_token`/`lease_expires_at`, `estimated_usd:112`, `litellm_key:114`.
- Job results: `db/tables/harbor.py:86` (`Job`) — note the docstring's argument for why there
  is no `pass_at_k` column; do not add one.
- Trials and per-dimension rewards: `db/tables/harbor.py:139`, `:238`; ingest at
  `services/api/src/ge_api/services/results.py` (already handles per-step namespacing and
  incomplete trial dirs) and `services/worker/src/ge_worker/ingest.py`.
- Worker service: `services/worker/src/ge_worker/{service,store,main}.py`, tests at
  `services/worker/tests/test_durability.py`.
- 014 is the P0 proof that one task goes through our own queue end to end; this is the same
  path at suite scale.
- Web stub describing the intended surface: `web/src/app/(app)/bench/page.tsx`.
