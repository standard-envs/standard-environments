---
id: 013
title: Backfill the existing Harbor job runs and close the trial-ingest gaps
spec: "§7.1 category A, §3.3, §8.7 item 3"
depends_on: [006]
estimate: S
---

## Context
Job and trial ingest is built: `ingest_job` walks a Harbor job directory, `results.py`
upserts on Harbor's own ids, promotes token/cost totals from
`TrialResult.compute_token_cost_totals()`, flattens `verifier_result.rewards` into
`trial_rewards` (namespacing per-step rewards), and classifies trial directories that have
no `result.json` as `incomplete` rather than dropping them. What is missing is coverage:
the database holds **8 trials and 16 reward rows**, while
`/Users/djb/Projects/datasets/data/harbor/jobs/` holds several job directories. Trials that
do not resolve to a task are also unaudited, and that join is the whole point of D11.

## Scope
In:
- Ingest every job directory under `datasets/data/harbor/jobs/` and record the counts.
- Report and fix trial→task resolution: `TrialOutcome.task_resolved` already computes it;
  after 003/006 the digests in `lock.json` should resolve against `tasks.digest`. Any that
  do not must be explained (pre-edit digests from before the harness change are expected —
  say so explicitly rather than leaving a silent zero).
- Assert the three category-A properties that matter, as tests over a real fixture job dir:
  `harbor_payload` round-trips the document verbatim; promoted columns match their payload
  source; `trial_rewards` has one row per reward dimension with the same values.
- Confirm the tolerant paths with fixtures: a trial dir with only `lock.json`
  (`incomplete`, "no result.json"), and one with `verifier/reward.json` but no
  `result.json` (`incomplete`, "graded but no result.json yet"). Neither may mint a row.
- Cost attribution: assert a `cost_attribution` row per costed trial, with
  `credential_source` recorded (D14 — a `byo_*` trial must be ineligible for delivery; if
  the column does not exist yet, add it here, it is one column and §5.3c names it).

Not in:
- Live trajectory streaming or ATIF rendering (§8.4i) — out of scope this wave.
- GT grades and calibration (P1).

## Acceptance
```
for d in /Users/djb/Projects/datasets/data/harbor/jobs/*/; do
  uv run python -m ge_api.cli job "$d"
done
psql -U ge -d ge \
  -c "select count(*) from jobs" -c "select count(*) from trials" \
  -c "select count(*) from trial_rewards" \
  -c "select count(*) from trials t join tasks k on k.digest = t.task_digest"
```
Trial and reward counts must exceed today's 8 and 16 and match the number of `result.json`
documents on disk; the join count must be stated and explained in the PR (target: every
trial whose `lock.json` digest exists in `tasks`).

Re-running the same loop adds zero rows.

```
uv run pytest services/worker/tests/test_ingest.py services/api/tests/test_corpus_ingest.py -q
```
passes with the new fixtures named above.

## Notes
- `services/api/src/ge_api/services/ingest.py:1028` (`ingest_job`), `:1144` (`_classify_trial`),
  `:1192` (`_ensure_submission` — reconstructs the `job_submissions` row a corpus job never had).
- `services/api/src/ge_api/services/results.py:95` (`read_trial_results`, which merges
  `_lock_task_digest`), `:212` (`ingest_trial_result`), `:314` (`_ingest_rewards`).
- Tables: `services/api/src/ge_api/db/tables/harbor.py:139` (`Trial`), `:238` (`TrialReward`),
  `services/api/src/ge_api/db/tables/ledger.py:71` (`CostAttribution`).
- `lock.json` is the only place the durable task digest appears — `TrialResult.task_id` is a
  path for local runs and `task_checksum` is the deprecated dirhash. Do not join on either.
