---
id: 212
title: Contributor qualification and reviewer promotion — the talent filter, made real
spec: "§8.3 (contributor gate), §6.2 (can_review), VISION_RFC §6, §7 'review'"
depends_on: [204, 218]
estimate: S
---

## Context
§8.3's contributor gate is the vision's talent filter: a prospective contributor's first
submission routes to a dedicated review queue, acceptance flips them to `contributor`, and the
top slice earns reviewer status. §6.2 makes the second half structural — "reviewing is a
capability, not a role" (`can_review`), which is what removes the entire subrole system
rl-studio carried.

Two thirds of this is already built and unexposed. `submissions.is_qualifying` is computed at
submit time from the contributor's status and deliberately not read live, so a contributor
promoted mid-review does not silently change queues
(`services/api/src/ge_api/services/review.py:145`). `_update_contributor_counts` (`:250`)
increments accepted/rejected counts and flips a `qualifying` contributor to `active` on
approval — the talent filter in one line. `Contributor` carries
`accepted_task_count`, `rejected_task_count`, `benchmark_inclusion_count`, and
`calibration_score` (`db/tables/identity.py:107`).

What is missing: the qualifying queue is not a queue anyone can open, `benchmark_inclusion_count`
and `calibration_score` are never written, and nothing grants `can_review` — the capability
exists (`db/tables/identity.py:61`, `deps.py:180`) with no path to acquiring it.

## Scope
In:
- A qualifying review queue: `GET /review/queue?queue=qualifying|general`, defaulting to
  general so the existing behaviour is unchanged, with the qualifying queue restricted to
  reviewers and admins. The two queues are the same pipeline with a filter, not a second
  state machine.
- Reputation inputs written where they are earned: `benchmark_inclusion_count` incremented by
  210's suite composition; `calibration_score` refreshed from the contributor-scoped
  `calibration_summaries` that 218 computes. Both are maintained at the event, matching the
  existing
  argument at `services/review.py:250` — cheap to keep, expensive to recompute.
- Reviewer promotion as an explicit, recorded admin action granting `Capability.CAN_REVIEW`,
  with the reputation figures shown alongside. Not automatic: §8.3 says the top slice *earns*
  reviewer status, and an automatic threshold on counters is gameable by volume.
- A contributor profile read: status, counts, calibration, benchmark inclusions, and the
  submissions behind each number — a reputation figure nobody can drill into is a figure
  nobody trusts, which is the same argument `calibration_points` exists for.
- One rule tested rather than assumed: a qualifying contributor's *second* submission before
  the first is decided does not jump to the general queue.

Not in:
- Payments or earnings (209).
- Public contributor profiles or leaderboards of contributors.
- Automatic revocation of `can_review`, and reviewer performance scoring.
- Changing `ReviewState` or the transition table.

## Spec gap
§8.3 defines reputation as "accepted count, calibration quality, benchmark inclusion rate" and
never says what the rate is over, or how the "top slice" is drawn. Left as an admin judgement
with the inputs displayed, which is deliberate here — but if reviewer promotion is ever meant
to be mechanical, the threshold and its window need stating, and `calibration_score`'s
definition (which window, which criteria, weighted how) needs to exist before anyone ranks on
it. Today it is a nullable float with no writer and no documented meaning.

## Acceptance
```
uv run pytest services/api/tests/test_qualification.py -q
```
passing, including:
- `test_first_submission_from_qualifying_contributor_lands_in_qualifying_queue`.
- `test_second_submission_before_first_decision_stays_qualifying`.
- `test_acceptance_promotes_qualifying_to_active` — asserting the existing behaviour survives
  the change, not re-implementing it.
- `test_qualifying_queue_requires_can_review`.
- `test_benchmark_inclusion_increments_on_suite_composition`.
- `test_calibration_score_refreshes_from_summaries`.
- `test_reviewer_promotion_is_admin_only_and_recorded`.
- `test_promoted_reviewer_can_claim_a_submission` — end to end through
  `services/review.py:182` (`claim`).

```
uv run pytest services/api/tests/test_review_pipeline.py -q
```
unchanged and green.

## Notes
- Contributor table and counters: `services/api/src/ge_api/db/tables/identity.py:107`
  (`Contributor`), `:159` (`ContributorDomain`).
- Capability plumbing: `db/tables/identity.py:61` (`UserCapability`),
  `packages/ge-core/src/ge_core/ports/identity.py` (`Capability`, `Principal.has`),
  `services/api/src/ge_api/deps.py:161` (`require_capability`), `:180` (`Reviewer`).
- Qualifying computation already in place: `services/api/src/ge_api/services/review.py:145`,
  promotion at `:263`.
- Review queue route to extend: `services/api/src/ge_api/routers/review.py:106`
  (`review_queue`).
- Calibration source: `db/tables/grading.py:140` (`CalibrationSummary`, nullable
  `contributor_id` — which is the grouping this ticket reads).
