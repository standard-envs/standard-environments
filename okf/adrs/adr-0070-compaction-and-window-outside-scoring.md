---
type: adr
title: "ADR-0070: A model's window and compaction are never part of scoring"
description: "Round identity, board rows and new cohort fingerprints leave out the context window and the compaction point; compaction is an off-by-default per-card checkbox set through each harness's own knob, on every provider."
resource: "services/api/src/ge_api/services/evaluation_config.py"
tags: [adr, rounds, scoring, compaction]
status: stable
timestamp: "2026-12-20"
sources:
  - "services/api/src/ge_api/services/evaluation_config.py"
  - "services/api/src/ge_api/leaderboard_serialization.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/dataset_leaderboard.py"
  - "services/api/src/ge_api/services/run_groups.py"
  - "services/api/src/ge_api/services/round_completion.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "web/src/lib/launch-options.ts"
  - "services/api/migrations/versions/20261220_round_identity_without_window.py"
related:
  - "okf/architectures/run-outcome-classification.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/harbor-harness-matrix.md"
---

# ADR-0070: A model's window and compaction are never part of scoring

Agreed in [STA-1098](https://linear.app/standard-environments/issue/STA-1098) on 2026-12-20. It replaces PR #4246, which made compaction a campaign and scoring dimension.

## Decision

A model's context window and the token count its agent compacts at have no relationship to a score. Two runs that differ only in either one belong to the same round, the same board row and the same cohort. Wherever either one splits them, that is a bug.

`ROUND_EXCLUDED_PATHS` lists `model_parameters.context_length` and `model_parameters.compact_at`. The round digest, `round_identity_sql` and the board projections all read that one registry. A stored document leaves `model_parameters` out when it is empty, so `ROUND_OPTIONAL_KEYS` drops it from the identity when those two were its only values. A run that froze only a window is then the round of a run that froze none. A trial's stored document keeps both values, so a run's own page still shows what it ran with.

## Compaction is the harness's own

Every agent compacts. Each harness does it with its own mechanism, and only the point differs. We never compact for an agent. We only set the knob in that harness's registry row (`CompactionSetting` in `ge_core/harbor/compaction.py`). That knob makes the harness compact at 90% of the model's window instead of at the window its own models assume. A harness with no knob in its row is sent nothing and keeps its own default.

The launch form offers this as a per-card checkbox, off by default (STA-1098, second change). It appears on a gateway pick only when the card's harness has a knob and the picked model lists a window inside the knob's range, with one rule for every provider. Every route records the model's window: a self-hosted route from its endpoint, an own-key route from the key's model listing, and a platform route from the platform catalog. A request states only the cards that are on (`{"<harness>": true}`); left out or `false` sends nothing. A run group's intent digest keeps each stated choice of a card that could compact, so a group stored with an explicit `false` replays under its old digest. Campaign forms do not offer it.

## Consequences

- Migration `1ae50c8d0c40` re-keys the stored trials. On 2026-12-20, 207 trials sat in 6 rounds and moved into 5, one of them joining 3 trials already on its digest. No completed round or campaign landed on a taken position.
- New run groups no longer put the window or compaction in their comparison fingerprint. Only the digest of the 18 earlier self-hosted groups is stored. It was hashed from the prepared task set at launch, so it cannot be rebuilt safely, and those groups keep their old fingerprint.
- Completing a round no longer forces compaction to match the source run.
- The active-job check still compares what each agent is told. It decides whether a new request is the same job, not whether two scores are comparable.
- Off by default changes what a request with no `compaction` means: a self-hosted run that compacted before now compacts only when its card is ticked. Recording a window on platform and own-key routes changes no round, since the window is not identity, and the active-job check compares it only for a route that compacts. A run group launched before the default flipped, with no `compaction` field, hashes the same as a new group with every card off; that replay is accepted, since compaction is never scoring.
