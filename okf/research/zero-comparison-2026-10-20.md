---
type: research
title: "Prepared comparison read mechanism experiment"
description: "Measured read time, SQL calls and JSON parity of prepared custom benchmark comparisons against the per-viewer document they replaced; the 80% target was not met."
tags: [zero, performance, leaderboard, evidence]
status: draft
sources:
  - id: zero-display-sync
    resource: "okf/architectures/zero-display-sync.md"
  - id: pr-1123
    resource: "https://github.com/davidbzyk/general-environments/pull/1123"
generated:
  by: "codex/zero-comparison"
  at: "2026-10-20T18:57:56Z"
---

# Prepared comparison read mechanism experiment

2026-10-20; local arm64 Mac, Python 3.13.12, repository Cloud SQL connector and root `.env` configuration; no credential values retained.

Dataset: benchmark `c01beb85-f6c3-41d8-969c-cd36a344ef8e`, default selection and explicit group `5c7ba0f0-59f9-4596-8449-5dc716279ace`, offset 0 with default selected-row metrics.

Before measurement, target was fixed at >=80% lower median total read time, exact document/page/metrics parity, and denied-viewer visibility rejection.

Each selection used a fresh application process and one physical Cloud SQL connection: first comparison build after startup, then four warm builds; connection setup was excluded.
Cloud SQL buffer state was uncontrolled; these measurements do not establish a cold database.

A session-private TEMP table was created before the measurement transaction; every source read and temporary JSON insertion/read ran in one REPEATABLE READ, READ ONLY transaction, with a 60s statement timeout.
No existing table, account, grant, IAM policy, migration or application configuration changed; the temporary table disappeared when its connection closed.

Baseline calls the actual `comparison_document` with a fresh database principal resolution per read; cached reads retrieve its exact JSON after conservative revalidation with the same principal, benchmark/group visibility, and evidence predicates.
Cached total includes principal resolution, `owned_detail`, current `read_groups(summary_only=True)`, run-group access/evidence guards, whole-trial-set authorization and metric-task visibility; transfer/decode is shown separately.

| Selection | First comparison build ms | Four warm baseline ms | Warm baseline median ms | Warm authorized prepared median ms | Warm transfer/decode median ms | Total reduction | Target |
|---|---:|---|---:|---:|---:|---:|---|
| default | 3599.899 | 2738.502, 2332.872, 2327.631, 2195.860 | 2330.251 | 556.144 | 45.933 | 76.13% | FAIL |
| explicit | 3560.974 | 2276.831, 2734.362, 2202.851, 2164.579 | 2239.841 | 550.028 | 32.710 | 75.44% | FAIL |

| Selection | Five authorized prepared samples ms | SQL calls baseline / prepared | Baseline warm SQL median ms | Canonical JSON bytes | Page rows / incomplete / metric snapshots |
|---|---|---:|---:|---:|---|
| default | 617.593, 584.719, 559.780, 530.202, 552.509 | 49 / 17 | 2055.598 | 832905 | 5 / 2 / 1 |
| explicit | 579.135, 538.854, 540.922, 560.776, 559.134 | 49 / 17 | 1994.309 | 551428 | 14 / 1 / 1 |

Both selections produced identical full document, page and metrics JSON across all five baseline and five cached reads in their respective unchanged snapshots; SHA-256 values below match every read.

| Selection | Document SHA-256 | Page SHA-256 | Metrics SHA-256 |
|---|---|---|---|
| default | `db6421a69291d85b0594589b5e337b36628c1286f6056a55e1e4cf5890df0a79` | `bad3497132cfc21a4ee4198e972daaeb541979d8c3d950e1d92d8d7df1c02e05` | `accaf412668c4d5e7554dbdaaad6094435ea2de313f424fa681c0046ff2707ad` |
| explicit | `39ae9aa744abb6c1b4339dbf6a598e1e2d19cc8607ef35f87d8ac68d6d84a19a` | `8f52b111d96236a930fcf3b3540eaf6593dc8a5b6848b828bb0aa5bc9f5ea08f` | `b11e8264fabb1657b4c2ae11f0fc4ad8d1dd451c94a75b809a545952b9dc8a12` |

SQL traces contain statement fingerprints, durations, table names and counts, without parameters or private result payloads; measured SQL time accounts for most authoritative-read latency.
The experiment removes scoring/observability reconstruction from the cached path, reducing source/transfer operations from 49 to 17, while conservative policy revalidation remains the dominant cached cost.

Actual `load_owned(..., edit=False)` rejects an ungranted synthetic contributor principal; the database contains zero eligible active, unrelated, unshared non-admin accounts, so authenticated denied-account evidence is unavailable.
Both measurement commands exit 1 after collecting all timings/parity checks because the real-account denial assertion cannot be satisfied; the raw logs retain this limitation.

The >=80% total-path target was NOT met for either selection; transfer-only timings exclude authorization and do not establish that target.
This establishes a backend mechanism comparison only: Zero transport, browser navigation, deployment, live-update behavior and real-account revocation remain unverified.

Commands (cwd `/Users/djb/Projects/general-environments/.worktrees/codex-zero-comparison`):

```sh
uv run python .review/performance-round5-mechanism.py --selection default > .review/performance-round5-default.jsonl 2> .review/performance-round5-default.stderr.log
uv run python .review/performance-round5-mechanism.py --selection explicit > .review/performance-round5-explicit.jsonl 2> .review/performance-round5-explicit.stderr.log
uv run python .review/performance-round5-denied-probe.py > .review/performance-round5-denied-probe.jsonl 2> .review/performance-round5-denied-probe.stderr.log
```

Raw evidence: `.review/performance-round5-{default,explicit}.jsonl` and `.review/performance-round5-denied-probe.jsonl`; the initial local import error occurred before database access and remains in `.review/performance-round5-import-error.log`.

## Deployed browser observations

Chrome on the same Mac visited the reported benchmark Analyze route on `dev.general-environments.ai`; the deployed release does not contain this PR. Existing persisted application data was retained throughout. HTTP caching was disabled for three reloads and enabled for three; this is not an application-cold experiment.

| HTTP cache | Navigation response start ms | Load event ms | First contentful paint ms |
|---|---:|---:|---:|
| disabled | 126.5 | 200.4 | 160 |
| disabled | 550.6 | 606.4 | 572 |
| disabled | 558.7 | 623.7 | 584 |
| enabled | 357.3 | 395.2 | 380 |
| enabled | 512.3 | 553.6 | 536 |
| enabled | 323.7 | 359.8 | 344 |

These default-route visits restored Group 2 and no selected rows. Browser Performance API entries showed no completed leaderboard or observability GETs. Explicit Group 1 navigation briefly showed loading rows, then rendered; its initial run-groups request took 982.6 ms. A UI Refresh likewise produced no completed comparison GET. Run-group polling continued at roughly five-second intervals. The warm flow did not reproduce the reported aggregate-query delay; this PR cannot be credited for those navigation results.

No same-release browser A/B, first-sync measurement, authenticated denied-viewer check, or live source-update test was completed. The comparison rollout remains unaccepted. Preserve the 80% target and complete those checks before rollout; these measurements do not justify expanding the scope or claiming the page is fixed.
