---
id: 006
title: Ingest all 480 apex tasks — resumable, idempotent, and measured
spec: "§8.6, §5.3d, §5.3e, §7.1 category C"
depends_on: [003, 004, 005]
estimate: M
---

## Context
The index holds 244 of 480 tasks, half of them now stale. Once the manifest is honest (003),
verification is sampled (004), and storage stops copying world bytes (005), the corpus can
be imported in one pass — and the import needs to be provably resumable and idempotent
rather than assumed so, because it is measured in tens of minutes and gets interrupted.

## Scope
In:
- One clean full import of all 480 tasks at `provenance = benchmark_reference`.
- Prove resumability: kill the process mid-run, re-run, and confirm the second run skips
  what the first finished and finishes the rest, with no duplicate rows.
- Prove idempotency: a third full run writes zero new task rows and reports 480
  `already_indexed`.
- Environment-image linking must survive both: every task links to `apex-agents-env:0.2.0`
  resolved to a `sha256:` digest, and the grader image is recorded via `--extra-image`.
- Record the run's numbers in the PR: elapsed time, bytes stored, digest sample rate,
  unresolved images.

Not in:
- Running or grading any of them (011, 015).
- Promoting anything to a listing. `benchmark_reference` provenance is enforced by
  `LISTING_PROVENANCE_TRIGGER` and must stay that way.

## Acceptance
```
uv run python -m ge_api.cli dataset \
  /Users/djb/Projects/datasets/data/harbor/apex-agents/tasks \
  --commit-every 25 \
  --extra-image apex-agents-grader:0.2.0
```
then
```
psql -U ge -d ge \
  -c "select count(*) from tasks where provenance='benchmark_reference'" \
  -c "select count(distinct (org,name)) from tasks" \
  -c "select count(*) from task_environment_images" \
  -c "select reference, resolved_digest is not null as resolved from environment_images"
```
must show 480 distinct `(org, name)`, at least 480 `task_environment_images` rows, and
`apex-agents-env:0.2.0` resolved to a digest.

Re-running the same command immediately afterwards must print
`ingested=0 existing=480 failed=0` and add zero rows (compare `select count(*) from tasks`
before and after).

## Notes
- CLI: `services/api/src/ge_api/cli.py`, `ge-ingest dataset` — flags already include
  `--limit`, `--dry-run`, `--commit-every`, `--allow-digest-drift`, `--extra-image`,
  `--provenance`.
- Resumability mechanism is `commit_every` plus the digest lookup at
  `services/api/src/ge_api/services/ingest.py:585`; the docstring at `:427` explains why the
  default is `None` and why the CLI passes a value.
- Image resolution memoizes per reference (`ImageCache`, `ingest.py:743`) — 480 tasks cost
  one `docker image inspect`, not 480.
- 482 entries exist under `tasks/`; two are `README.md` and `dataset.toml`, not tasks.
