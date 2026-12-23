# demo-sheet — a known-good ge task

A minimal, end-to-end-validated reference task. It exercises the whole loop:
`se task init` scaffolding, ge-criteria against a CSV artifact, the platform
verifier image, and both reward bounds of the §3.4 validity gate.

Verified with harbor 0.28.0 and `ge-verifier:0.4.8` (the structure, profile and canary
checks, all `PASS`, are cut here):

```
$ se task validate . --skip-quality
Reward bounds
  0.00  nop: ok
  1.00  oracle: ok

Quality
  SKIP  LLM quality check (--skip-quality) -- not established, so the outcome below cannot be `passing`

checks_failed: both rungs are clean; quality was skipped, and a skipped check is not a passed one
```

## The three wiring details that make it work

1. `tests/Dockerfile` does `FROM ge-verifier:0.4.8` — this, not a
   `docker_image` key, is how a task selects the platform verifier image.
2. `task.toml` declares `artifacts = [{ source = "/app/summary.csv" }]` — a
   separate verifier sees only copied artifacts, so without this every
   criterion grades an empty workspace and scores 0.0.
3. `tests/test.sh` is `exec ge-rewardkit /tests` — no `uvx`, because the image
   already has rewardkit and ge-criteria.

Every criterion passes `name=`, so the scores in `reward-details.json` carry
stable ids that `gt-grades.json` can key against (SPEC §3.3). Without it,
rewardkit auto-names them all `sheet_cell_matches:summary.csv`.

Requires `ge-verifier:0.4.8` to be built locally:

```bash
uv run python scripts/build_verifier_image.py
```
