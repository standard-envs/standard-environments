---
id: 106
title: The verifier as a second phase — per-criterion results and judge reasoning
spec: "D21, §8.4i item 3, §5.2, §5.3a, §5.2a"
depends_on: [105]
estimate: M
---

## Context
§8.4i is precise about the shape: the agent container is torn down before grading (D9), so
verifier output is "a distinct stage, not more trajectory steps" — collect, verifier
container starts, rewardkit runs, `reward.json` + `reward-details.json`. A viewer watching a
run needs to see *why* it scored what it did, and `reward-details.json` carries per-criterion
results and judge reasoning.

The grade-panel module exists (`web/src/modules/grade-panel/module.tsx`, 219 lines) and
renders a `GradeReport` from fixtures. On the server, `trial_rewards`
(`services/api/src/ge_api/db/tables/harbor.py:238`) flattens `VerifierResult.rewards` — the
per-*dimension* map — so dimension scores are queryable. Per-*criterion* results are not
stored anywhere: `reward-details.json` is rewardkit's output and nothing reads it.

That gap matters beyond display. Per-criterion results keyed by criterion id are what
`gt_grades` (`services/api/src/ge_api/db/tables/grading.py:34`) joins against, which is what
makes judge-vs-GT agreement computable — §5.2 calls that the moat. So this ticket is both the
authoring feedback surface and the substrate calibration needs.

## Scope
In:
- Ingest `reward-details.json` into a normalized per-criterion table keyed on
  `(trial_id, dimension, criterion_id)` with score, weight, pass/fail, and judge reasoning
  text. Category B (§7.1) — we query it relationally and it is what `gt_grades` joins to, so
  no jsonb blob.
- Second-phase streaming: after the agent phase closes (105), the same SSE connection emits
  verifier events — collect started, verifier container started, per-criterion results as
  they resolve, then the dimension rewards. Ending on the aggregate rather than starting from
  it is the point: the score is a conclusion, and the criteria are the argument.
- **Void is rendered as void.** §5.3a: an exception means no reward file was produced and the
  trial is void, not failed. The stream must surface `RewardFileNotFoundError` and friends as
  their own terminal state, never as 0.0. 009 established the vocabulary for the gate; this
  is the same distinction on the run surface.
- Judge failure is visible as a judge failure. §5.3a: only `litellm.Timeout` is caught
  upstream, and 016 hardens that path — the display must not present a retried-then-recovered
  judge and a clean first-pass judge as identical, because during authoring the difference is
  diagnostic.
- Web: grade-panel driven by real per-criterion data, with judge reasoning expandable per
  criterion. Its props contract does not change; the host supplies a fuller `GradeReport`.
- The dimension/criterion relationship rendered as what it is (§5.2a): subdirectories are
  named reward dimensions, criteria live inside them, and `tests/reward.toml` aggregates over
  them. A flat list of criteria with one number at the bottom misrepresents the structure and
  makes weights unreadable.

Not in:
- Capturing ground-truth grades or computing calibration. The tables exist
  (`gt_grades`, `calibration_points`, `calibration_summaries` in `db/tables/grading.py`) and
  filling them is P1's review half, not the authoring loop.
- Verifier comparison side-by-side (rewardkit supports it; a reviewer feature, not this).
- Re-running only the verifier against a completed trial. Attractive for authoring iteration,
  and blocked by a real constraint — see the spec note below.

## Acceptance
```
uv run pytest services/api/tests/test_reward_details.py services/worker/tests/test_ingest.py -q
```
passes, including:
- `test_reward_details_ingest_is_per_criterion` — a real `reward-details.json` fixture yields
  one row per criterion with weight and reasoning preserved, and the dimension scores in
  `trial_rewards` are unchanged by this ticket (it adds a table, it does not re-derive an
  existing one).
- `test_criterion_ids_join_to_gt_grades` — insert a `gt_grades` row on the same
  `(trial_id, criterion_id)` and assert the join returns both scores. This is the property
  §5.2 depends on; assert it now, before anything is built on top of it.
- `test_void_trial_yields_no_criterion_rows_and_a_void_state` — a trial dir with no reward
  file produces zero rows and a recorded void, not zeros.
- `test_ingest_is_idempotent` — re-ingesting the same trial changes no counts.

```
cd web && pnpm test
```
includes a grade-panel test that a criterion with judge reasoning renders it, and that a
dimension with no criteria renders as a dimension rather than disappearing.

Manual: run a task with a judge rubric through 104, watch the verifier phase resolve
criterion by criterion, and confirm the final aggregate matches
`psql -c "select dimension, value from trial_rewards where trial_id = …"`.

## Notes
- `TrialReward`: `services/api/src/ge_api/db/tables/harbor.py:238`. Reward ingest and
  per-step namespacing: `services/api/src/ge_api/services/results.py:314` (`_ingest_rewards`).
- `GtGrade` is `services/api/src/ge_api/db/tables/grading.py:34` and its docstring already
  states the join key is rewardkit's criterion id. Honour it exactly — a criterion id we
  normalize, prefix, or slugify on the way in is a join that silently returns nothing.
- Real verifier output to use as fixtures lives under `docs/spike/jobs/*/*/verifier/`
  (`reward.txt`, `test-stdout.txt`); note these spike runs predate a judge rubric, so a
  judge-reasoning fixture has to come from a real judged run.
- §5.3a's verified constraints belong in the renderer's assumptions: reward names come from
  the *directory*, not the TOML filename, and multiple TOMLs in one directory silently merge
  into one averaged score. A UI that labels a dimension by filename will be wrong.
- Grade panel: `web/src/modules/grade-panel/module.tsx`; contract in
  `web/src/modules/types.ts` (`grade` resource, `grade.setGroundTruth` action already
  declared and capability-gated on `canReview`).

## Spec gap
§5.3a records that `tests/` **is the verifier image build context and is not uploaded at
runtime**, so changing any criterion requires a docker build — and it names this as a direct
tax on the author→test→fix loop (§6.4). The spec then never says what to do about it. A
verifier-only re-run against a completed trial's artifacts would be the obvious mitigation
and is not described anywhere; whether it is even sound depends on whether `collect` output
is retained after grading, which no section states. Flagged rather than designed here.
