---
okf_summary_path: okf/runbooks/beast-wheel-validation.md
---

> **OKF summary:** [`okf/runbooks/beast-wheel-validation.md`](../okf/runbooks/beast-wheel-validation.md)
> This legacy document remains the complete reference until migration is verified.

# Beast RewardKit wheel validation

Use the repository validator before accepting a Beast-built `harbor-rewardkit`
wheel:

```bash
uv run python scripts/validate_beast_wheel.py /path/to/harbor_rewardkit-*.whl
```

Add `--json` for a machine-readable `beast-wheel-validation-v1` report. The
command exits `0` for a compatible wheel, `2` when an offline capability check
fails, and `3` when the wheel is compatible but a requested live AGY call
fails.

## Score contract

The metric reports two separate percentages:

- `capability_score` is the passed weight divided by the executed weight.
- `validation_coverage` is the executed weight divided by the total 100 points.

The default check is intentionally offline. It installs the wheel into a fresh
target directory, imports RewardKit, verifies the required judge registry and
reference field, and exercises the AGY command builder and result parser. Those
checks cover 80 points, so a fully passing offline wheel reports 100% capability
at 80% coverage with status `compatible`.

| Check | Weight |
| --- | ---: |
| Valid `harbor-rewardkit` wheel archive | 5 |
| Installed RewardKit imports | 10 |
| `agy`, `claude-code`, and `codex` judges registered | 15 |
| Agent judge accepts a reference | 15 |
| AGY command and effort construction | 20 |
| AGY structured-result parsing | 15 |
| Authenticated AGY call | 20 |

## Optional live validation

A live check is never selected implicitly. Name the exact model, and optionally
its effort, when authenticated AGY validation is intended:

```bash
uv run python scripts/validate_beast_wheel.py \
  /path/to/harbor_rewardkit-*.whl \
  --live-agy-model gemini-3.7-flash-low \
  --live-agy-effort low
```

A successful live call raises coverage to 100% and changes the status to
`live_validated`. A failed live call leaves the status `compatible`, reports
100% coverage and an 80% capability score, and exits `3`. The live command uses
the operator's existing AGY authentication and may consume provider quota.

The validator executes code from the supplied wheel. Run it only in an
environment where executing that artifact is acceptable.
