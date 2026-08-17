---
id: 210
title: Benchmark suite composition — a suite is a bundle of task versions, not a query
spec: "§8.3, §8.6, VISION_RFC §6, §8.4f, §8.1 (benchmark_only)"
depends_on: [205, 110]
estimate: L
---

## Context
§8.3's suite composer is one sentence with a lot inside it: "admin/curator selects accepted
`benchmark_only`-licensed tasks into a versioned suite; suite composition is itself a bundle
(list of task refs + commits) so it's reproducible." VISION_RFC §6 adds the property that
makes it credible — the benchmark is drawn from a maintained catalog customers can inspect but
that is never public, and it **rotates rather than saturates** as new tasks are accepted.

Nothing of this exists. `datasets` holds Harbor's `DatasetManifest` for ingested corpora
(`services/api/src/ge_api/db/tables/harbor.py:265`), which is the shape a suite wants but is
category A — records we receive and never author. A suite is ours: we compose it, version it,
and publish results from it. `/bench` is a `RouteStub` (`web/src/app/(app)/bench/page.tsx`).

The apex corpus is the launch suite (§8.6), and it is already imported at
`provenance = benchmark_reference` — deliberately unsellable, enforced by
`LISTING_PROVENANCE_TRIGGER`. So suite composition must handle two populations with different
commercial rules: our own reference corpus, and contributed tasks licensed `benchmark_only`.

## Scope
In:
- `benchmark_suites` and `benchmark_suite_tasks` — category B, normalized. A suite version
  pins **task version + digest**, never a name, so a published result stays reproducible when
  the task moves on. Suite versions are immutable once published; rotation mints a new suite
  version rather than editing one.
- Eligibility, checked at composition and re-checked at publish:
  - task state `accepted`;
  - license `benchmark_only`, or provenance `benchmark_reference` (our corpus);
  - the validity gate passed for that exact digest;
  - diagnostics present for that digest (P1 110), because "it discriminates" is the claim a
    benchmark makes and an uninstrumented task cannot support it;
  - **platform-metered trials only** — §5.3c makes a `byo_*` trial ineligible for benchmark
    inclusion, and P1 103 enforces that at submission, which a task promoted later never
    revisits (202's gap 2). Composition is the second enforcement point.
- Composition service with an explicit curator action per task — selection is a recorded
  decision with a reason, not a saved query. A suite that re-evaluates a filter at read time
  is a suite whose published results stop meaning anything.
- Suite export as a bundle in the §8.1a sense (reuse 207's packaging): manifest of task refs +
  digests, so a suite can be handed to a third party and re-run.
- Rotation support: `supersedes_suite_version`, and a diff view (`added`, `removed`,
  `retained`) between two versions of the same suite, which is what makes "rotates rather than
  saturates" an auditable claim.
- Admin-only mutation; `bench` read stays open per the existing nav (`web/src/lib/nav.ts`
  shows `/bench` to everyone) — with the strict rule that suite *composition* being visible
  never implies task *content* being visible (206's entitlements still apply).

Not in:
- Running the suite and publishing a leaderboard (211).
- The contributor-side qualifying gate (212).
- Promotion outward to Harbor's registry (§8.7) — a distribution decision, later.
- Any change to how the apex corpus was ingested (P0 003–006 own that).

## Spec gap
**What makes a *task* qualify for the benchmark is undefined.** VISION_RFC §6's "qualifying
task" gate is about admitting *contributors*; §8.3's composer says only that a curator selects
`benchmark_only` tasks. Between them, no threshold is stated for the task itself — and §8.4f
supplies exactly the instruments a threshold would use (discrimination, hint-curve shape,
calibration agreement, gate history) while stopping short of naming a bar. §8.4e is blunt that
"a task where every agent gets the same result at the standard rung carries no ranking
information however clean its curve", which reads like an eligibility rule nobody wrote down.

This ticket implements eligibility as *diagnostics must exist and the gate must have passed*,
and surfaces discrimination and curve shape to the curator without thresholding on them. The
threshold — if there is to be one, and whether it is mechanical or curatorial — is a real open
decision that belongs in the spec.

## Acceptance
```
uv run pytest services/api/tests/test_benchmark_suites.py -q
```
passing, including:
- `test_suite_pins_task_digest_not_name` — mutating the task afterwards leaves the suite row
  pointing at the original digest.
- `test_published_suite_version_is_immutable` — adding a task to a published version is a 409.
- `test_ineligible_license_rejected` — a `non_exclusive` listing's task cannot be composed.
- `test_benchmark_reference_corpus_is_eligible` — the apex population, which is *not*
  `benchmark_only` licensed and must still compose.
- `test_task_without_diagnostics_is_rejected`.
- `test_task_failing_validity_gate_is_rejected`.
- `test_byo_credential_trials_block_suite_inclusion` — the second enforcement point.
- `test_rotation_diff_reports_added_removed_retained`.
- `test_non_admin_cannot_compose`.
- `test_suite_visibility_does_not_imply_task_content_access` — a viewer sees the suite's
  composition and still gets 404 on an ungranted task.

```
uv run python -m ge_api.cli suite export --suite <id> --out /tmp/suite && ls /tmp/suite
```
shows a manifest of task refs + digests that 207's packaging produced.

## Notes
- Category A precedent not to imitate: `Dataset` (`db/tables/harbor.py:265`) stores Harbor's
  `DatasetManifest` payload. A suite is authored by us, so it is category B with real columns
  (§7.1's rule: "jsonb for records that arrive validated from outside; columns for anything we
  write, constrain, or join").
- Provenance and the sale ban: `TaskProvenance` (`packages/ge-core/src/ge_core/models/task.py:31`),
  `LISTING_PROVENANCE_TRIGGER` (`db/tables/tasks.py:186`).
- Gate rows to check: `ValidityGateResult` (`db/tables/tasks.py:189`), `passed` is generated.
- Diagnostics join (P1 110) is by `(task_id, digest)`; a suite must use the same pair or the
  eligibility check silently passes on stale evidence.
- 007's visibility ladder has a `benchmark` value set only by review — suite inclusion is the
  event that writes it.
- Web stub with the intended summary: `web/src/app/(app)/bench/page.tsx`.
