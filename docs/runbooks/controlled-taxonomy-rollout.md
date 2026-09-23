# Controlled taxonomy rollout

This runbook applies taxonomy `v1` to the finite backlog of reachable benchmark
tasks. A deployed migration creates the tables; it does not classify the
existing corpus. Completion requires the strict status command, API checks, and
browser checks below.

## Evidence and safety setup

Run from the merged commit in a clean isolated worktree. Record the exact web
and API origins used for acceptance; do not substitute a local service when
claiming production completion.

```bash
git fetch origin main
export TAXONOMY_COMMIT_SHA="$(git rev-parse HEAD)"
git merge-base --is-ancestor "$TAXONOMY_COMMIT_SHA" origin/main

export TAXONOMY_WEB_ORIGIN="https://<production-web-origin>"
export TAXONOMY_API_ORIGIN="https://<production-api-origin>"
export TAXONOMY_RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-${TAXONOMY_COMMIT_SHA}"
export TAXONOMY_EVIDENCE_DIR=".ge-data/taxonomy-rollout/${TAXONOMY_RUN_ID}"
mkdir -p "$TAXONOMY_EVIDENCE_DIR"
printf '%s\n' \
  "commit_sha=${TAXONOMY_COMMIT_SHA}" \
  "web_origin=${TAXONOMY_WEB_ORIGIN}" \
  "api_origin=${TAXONOMY_API_ORIGIN}" \
  >"$TAXONOMY_EVIDENCE_DIR/provenance.txt"
```

Obtain the deployed web and API revisions from their deployment providers and
append them to `provenance.txt`. They must contain the merged commit before any
live acceptance result is retained.

Use a dedicated `GE_API_TAXONOMY_OPENROUTER_API_KEY`. Its OpenRouter key must
have a non-null hard spend limit and enough remaining allowance for the next
stage. The CLI calls `GET /api/v1/key` before storage or database work, records
the key label, cap, remaining allowance, reset policy, and starting usage, and
never records the secret. Missing, uncapped, or exhausted keys are refused.

The report path is part of the operation. Keep using the same path to resume a
stage. Do not copy a report between modes, commits, scopes, limits, keys, or
budgets.

## Baseline

```bash
uv run ge-ingest controlled-taxonomy-status \
  --as-user dev-admin \
  | tee "$TAXONOMY_EVIDENCE_DIR/status-before.json"
```

The dated planning snapshot was 100,045 current tasks and 111,998 reachable
tasks with no `v1` assignments. Those figures are context only. The live status
output is authoritative.

## Deterministic dry run

The dry run samples current publications with a stable seed. It selects at most
one seeded task from each current benchmark before filling the remaining sample
from current tasks. It writes per-task evidence digests, decisions, confidence,
model route, fallback reason, request identifiers, tokens, and cost to the
report without writing classification runs, assignments, or scalar projections.

```bash
uv run ge-ingest controlled-taxonomy-backfill \
  --report-json "$TAXONOMY_EVIDENCE_DIR/dry-run.jsonl" \
  --max-tasks 200 \
  --batch-size 200 \
  --max-cost-usd <approved-dry-run-budget> \
  --concurrency 4 \
  --seed 20260923 \
  --current-only \
  --commit-sha "$TAXONOMY_COMMIT_SHA" \
  --as-user dev-admin
```

Review every fallback and unresolved row and a random sample of accepted rows
against the retained task evidence. Stop unless at least 95% of reviewed
primary domains and 95% of reviewed primary capabilities are correct and no
systematic error remains. Use the measured per-task cost to set the canary and
full-rollout caps.

## Applied canary

```bash
uv run ge-ingest controlled-taxonomy-backfill \
  --report-json "$TAXONOMY_EVIDENCE_DIR/canary.jsonl" \
  --apply \
  --max-tasks 100 \
  --batch-size 25 \
  --max-cost-usd <approved-canary-budget> \
  --concurrency 4 \
  --current-only \
  --commit-sha "$TAXONOMY_COMMIT_SHA" \
  --as-user dev-admin

uv run ge-ingest controlled-taxonomy-status \
  --as-user dev-admin \
  | tee "$TAXONOMY_EVIDENCE_DIR/status-after-canary.json"
```

The canary must have zero unresolved tasks. Verify its database rows, API
facets, combined filters, and browser behavior before increasing either limit.

## Current and historical backlog

Choose task and cost limits that fit the approved provider cap. Each apply batch
uses a fresh database transaction. Rerunning the exact command resumes from
missing assignments and restores cumulative report cost.

```bash
uv run ge-ingest controlled-taxonomy-backfill \
  --report-json "$TAXONOMY_EVIDENCE_DIR/current.jsonl" \
  --apply \
  --max-tasks <current-task-budget> \
  --batch-size 100 \
  --max-cost-usd <approved-current-budget> \
  --concurrency 4 \
  --current-only \
  --commit-sha "$TAXONOMY_COMMIT_SHA" \
  --as-user dev-admin

uv run ge-ingest controlled-taxonomy-backfill \
  --report-json "$TAXONOMY_EVIDENCE_DIR/historical.jsonl" \
  --apply \
  --max-tasks <historical-task-budget> \
  --batch-size 100 \
  --max-cost-usd <approved-historical-budget> \
  --concurrency 4 \
  --historical-only \
  --commit-sha "$TAXONOMY_COMMIT_SHA" \
  --as-user dev-admin
```

Each model-backed taxonomy operation holds a database advisory lock. A second
dry run, apply, or correction exits `6` before model calls. Exit `75` is a
retryable provider-wide failure. Honor the journal's `retry_after_seconds`
value, then fix shared evidence, storage, accounting, or classifier failures
before retrying unresolved work.

The journal atomically records `batch_started` before model calls and a terminal
record after commit. A restart reconciles an open batch from current assignments
and the dedicated key's usage delta. It exits `7` when provider metadata is
unavailable, usage moved backwards, the reset epoch changed, or cost cannot be
proved. Do not delete or recreate the report to bypass that block.

## Explicit correction

Correction is limited to named reachable benchmark tasks. It reconstructs the
same evidence, appends a new immutable run, and repoints current assignments
only if the replacement is accepted. A failed correction keeps the prior
assignments and leaves the latest attempt unresolved.

```bash
uv run ge-ingest controlled-taxonomy-backfill \
  --report-json "$TAXONOMY_EVIDENCE_DIR/correction-<task-id>.jsonl" \
  --apply \
  --task-id <task-uuid> \
  --max-tasks 1 \
  --batch-size 1 \
  --max-cost-usd <approved-correction-budget> \
  --concurrency 1 \
  --commit-sha "$TAXONOMY_COMMIT_SHA" \
  --as-user dev-admin
```

## Completion proof

```bash
uv run ge-ingest controlled-taxonomy-status \
  --require-complete \
  --as-user dev-admin \
  | tee "$TAXONOMY_EVIDENCE_DIR/status-complete.json"

curl --fail-with-body --silent --show-error \
  "$TAXONOMY_API_ORIGIN/datasets/facets" \
  >"$TAXONOMY_EVIDENCE_DIR/facets.json"

curl --fail-with-body --silent --show-error \
  "$TAXONOMY_API_ORIGIN/datasets?domain=<domain-key>" \
  >"$TAXONOMY_EVIDENCE_DIR/domain-results.json"

curl --fail-with-body --silent --show-error \
  "$TAXONOMY_API_ORIGIN/datasets?capability=<capability-key>" \
  >"$TAXONOMY_EVIDENCE_DIR/capability-results.json"

curl --fail-with-body --silent --show-error \
  "$TAXONOMY_API_ORIGIN/datasets?domain=<domain-key>&capability=<capability-key>" \
  >"$TAXONOMY_EVIDENCE_DIR/combined-results.json"
```

Strict status succeeds only when every reachable benchmark task has `v1`
assignments and every task's latest attempt is accepted. Validate every facet
key against the `v1` registry and confirm the filtered tasks carry the selected
axes.

Open `${TAXONOMY_WEB_ORIGIN}/benchmarks` with computer use. Retain evidence that:

- Domain and Capability options contain controlled labels only.
- Selecting either axis writes its stable key to the URL.
- Repeated values remain OR within an axis and Domain plus Capability is AND.
- Removing a selected chip removes its URL value and refreshes results.
- The browser's facet and result requests call `TAXONOMY_API_ORIGIN` and return
  successful responses.

Exit codes are `0` complete, `2` invalid or unauthorized, `3` incomplete, `4`
latest attempt unresolved, `5` application budget exhausted, `6` lock held,
`7` accounting blocked, and `75` retryable provider failure.
