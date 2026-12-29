---
type: runbook
title: "Runbook: Controlled Taxonomy Rollout"
description: "Apply taxonomy v1 to the existing benchmark tasks with ge-ingest: baseline, dry run, canary, backlog, correction, and the strict completion proof."
resource: "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
tags:
  - runbook
  - taxonomy
  - backfill
  - beast
timestamp: "2026-10-12T04:34:56Z"
status: stable
sources:
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/services/controlled_taxonomy.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
  - "services/api/src/ge_api/services/fork_taxonomy_backfill.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_status.py"
verified:
  by: "claude/storage-unreachable-503"
  at: "2026-10-12T09:31:16Z"
  details: "Attestation only (task storage unreachable, 2026-10-12): controlled_taxonomy_backfill asks the store's ObjectStorage.is_transient instead of keeping its own list of GCS exceptions; an evidence-storage failure still aborts the batch as retryable. Earlier: Docs folded into okf (2026-10-03): the legacy runbook becomes this note; text unchanged apart from the title."
  method: "Searched the body for retryable, evidence-storage and transient against controlled_taxonomy_backfill's except clause at this head; the sentence on an evidence-storage failure still holds. Earlier: Moved from docs/runbooks/controlled-taxonomy-rollout.md (2026-10-03). Checked that ge-ingest is registered in services/api/pyproject.toml and that every ge-ingest flag the runbook uses (22 of them, from --max-cost-usd to --acknowledge-accounting-block) is defined in cli.py or the controlled_taxonomy services. The procedure text was carried over as last edited in PR 653 and no command was run."
  status: pass
stale_after: "2027-03-30T00:00:00Z"
related:
  - "okf/datasets/dataset-taxonomy-publication.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Controlled Taxonomy Rollout

This runbook applies taxonomy `v1` to the finite backlog of reachable benchmark
tasks. A deployed migration creates the tables; it does not classify the
existing corpus. Completion requires the strict status command, API checks, and
browser checks below.

## Existing shared key on Beast

Use `--budget-mode application` for the existing Beast protocol: Jev primary,
with `GE_API_TAXONOMY_FALLBACK_TRANSPORT=none` (the default): Jev's own low-confidence
answer is committed as its best guess and an outright Jev failure stays unresolved.
OpenAI's safety filter refused biology tasks sent through the former
`codex/gpt-6-luna:medium` subscription fallback. Load the checkout's
`.env` and `~/.config/ge/orchestrator.env`; keep key values out of logs and shell
arguments. This mode does not require another key or a provider-side cap.
Run from a separate merged checkout, leaving `~/ge-release` to the dataset worker.
When `GE_API_TAXONOMY_GATEWAY_URL` and `GE_API_TAXONOMY_GATEWAY_KEY` are both set, this
mode calls Jev through our gateway instead of on the OpenRouter key; with only one set it
exits `2` and names the other. A budget ledger is tied to the key it was opened with, so
a ledger opened on the OpenRouter key is refused after the move and a new one is needed.

Pass the same `--budget-ledger` and `--total-cost-usd 10` to every stage. Each stage
keeps its own `--report-json` and `--max-cost-usd`; request-level costs in the shared
ledger stop new paid calls at the cumulative allowance across sampling, retries
and restarts. Already-started calls finish and can exceed that allowance.
Only accepted tasks consume a stage's task quota; unresolved attempts remain
pending. Resumes process fresh tasks first; `--retry-unresolved` retries prior
unresolved tasks after fresh work is exhausted. Cached answers retain provenance
while recording zero new calls, tokens or cost.
Classifier prompt revisions reuse this ledger and its cumulative allowance, but
reuse only responses from the same classifier version. Old request intents
without a version inherit the ledger header's original classifier version.
Dropping the fallback (`GE_API_TAXONOMY_FALLBACK_TRANSPORT=none`) also reuses this
ledger and its charges. The move is one-way: the ledger records `fallback_dropped`
and then refuses to reopen with any fallback route, and code from before this record
existed refuses the ledger. Any other fallback-route change is refused, and each stage
report still needs a new file because a stage is pinned to one fallback policy.
After a quality failure, retain the rejected stage and start a new sample report
at the merged correction commit. Stage journals remain pinned to their original
commit and classifier version; the global $10 allowance does not restart.
Use the 200-task current sample with a $1 stage allowance, then the 100-task
canary in 25-task batches with another $1 allowance, then current and historical
passes with the remaining allowance and 100-task batches. Retain the quality,
backup and acceptance gates below. Sampling answers are reused when their exact
evidence appears in apply stages.

```bash
uv run ge-ingest controlled-taxonomy-backfill \
  --budget-mode application \
  --budget-ledger "$TAXONOMY_EVIDENCE_DIR/budget.jsonl" \
  --total-cost-usd 10 \
  --report-json "$TAXONOMY_EVIDENCE_DIR/dry-run.jsonl" \
  --max-tasks 200 --batch-size 25 --max-cost-usd 1 \
  --concurrency 4 --seed 20261001 --current-only \
  --commit-sha "$TAXONOMY_COMMIT_SHA" --as-user dev-admin
```

The ledger records intent before each call and the response before its charge.
A crash after response storage recovers without another paid call. A pending paid
request without a readable response, or a response without a known charge, stops
the operation with accounting status 7. Do not clear or replace the ledger to
resume. After establishing the exact request charge, rerun the same stage with
`--reconcile-request <ledger-request-id> --reconciled-cost-usd <known-cost>` and
`--reconciliation-evidence <receipt-reference>`. The CLI appends the evidence and
charge before resuming; it refuses changes to already-known costs. Shared-key usage cannot establish that
request's charge. Budget exhaustion stops new paid calls and lets in-flight
classifications finish. Retryable provider limits also stop queued work and drain
in-flight calls before returning retryable status. Report the final charges,
including any overshoot.

`--concurrency 100` admits up to 100 classifications at once. The ledger lock
covers intent and completion writes, not provider waits. Identical in-flight
evidence on the same route shares one provider call. To allow 100 concurrent
subscription fallbacks too (only when one is configured), set
`GE_API_TAXONOMY_SUBSCRIPTION_MAX_CONCURRENCY=100`.
Changing concurrency or the merged commit requires a new stage report; retain
the same budget ledger, prior reports and cumulative charges.

The dedicated capped-key instructions below apply to the default `provider` mode.

## Evidence and safety setup

Run from the merged commit in a clean isolated worktree. Record the exact web
and API origins used for acceptance; do not substitute a local service when
claiming production completion.

```bash
git fetch origin main
export TAXONOMY_COMMIT_SHA="$(git rev-parse HEAD)"
git merge-base --is-ancestor "$TAXONOMY_COMMIT_SHA" origin/main || exit 1

export TAXONOMY_WEB_ORIGIN="https://<production-web-origin>"
export TAXONOMY_API_ORIGIN="https://<production-api-origin>"
export TAXONOMY_RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-${TAXONOMY_COMMIT_SHA}"
export TAXONOMY_EVIDENCE_DIR=".ge-data/taxonomy-rollout/${TAXONOMY_RUN_ID}"
umask 077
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

This mode ignores the gateway settings, because its budget is the OpenRouter key's own
balance. Use a dedicated `GE_API_TAXONOMY_OPENROUTER_API_KEY` with a non-null hard spend
limit. Each dry run, canary, current, historical, and correction stage has its
own `--max-cost-usd`. Before starting each stage, set the dedicated key's hard
limit so its reported remaining allowance is no greater than that stage's
budget. For a key whose limit uses the same usage period, this means setting
the hard limit to at most its current usage plus the stage budget. After
authorizing the admin and taking the database lock, the CLI calls
`GET /api/v1/key` before storage or model work. It records the key label, cap,
remaining allowance, reset policy, and starting usage, and never records the
secret. Missing, uncapped, or exhausted keys are refused.

Keep the key exclusive to taxonomy work while a journal has an open batch.
Usage by another process during that interval cannot be separated from the
batch's provider delta. If provider usage advances while no batch is open, the
CLI advances the journal checkpoint without charging the increase to that
journal. The completed response costs already include the settled work. If a
batch has incomplete accounting, the CLI charges later provider settlement to
that batch before accepting an accounting acknowledgement.

Use the same report path to resume a stage. Do not copy a report between modes,
commits, scopes, task limits, keys, or concurrency settings. A changed
application budget or provider cap is recorded in the journal. A changed
provider reset policy also requires
`--acknowledge-provider-reset`.

## Baseline

```bash
uv run ge-ingest controlled-taxonomy-status \
  --as-user dev-admin \
  | tee "$TAXONOMY_EVIDENCE_DIR/status-before.json"
```

The dated planning snapshot was 100,045 current tasks and 111,998 reachable
tasks with no `v1` assignments. Those figures are context only. The live status
output is authoritative. `recorded_cost_usd` is the subtotal of known row costs;
`unknown_cost_runs` reports rows excluded from that subtotal.

Before the canary, export the legacy scalar values for every benchmark task.
Keep this file access-controlled beside the rollout evidence and retain its
digest. Configure a libpq service plus a mode-`0600` password file, then expose
only the service name to the shell. Do not put the database password in a URL,
command argument, or shell history.

```bash
export TAXONOMY_PSQL_SERVICE="service=ge-taxonomy-rollout"
psql "$TAXONOMY_PSQL_SERVICE" --csv -c \
  "SELECT task_id, domain, category FROM tasks
   WHERE provenance = 'benchmark_reference'" \
  >"$TAXONOMY_EVIDENCE_DIR/legacy-scalars.csv"
chmod 600 "$TAXONOMY_EVIDENCE_DIR/legacy-scalars.csv"
shasum -a 256 "$TAXONOMY_EVIDENCE_DIR/legacy-scalars.csv" \
  >"$TAXONOMY_EVIDENCE_DIR/legacy-scalars.sha256"
```

This restore recipe assumes the baseline status reports zero `v1` assignments.
If it does not, export the assignment rows too and extend the transaction to
restore them. Do not delete pre-existing assignments.

If the canary must be rolled back, derive the exact task and classification IDs
owned by the rollout from the journal. Each applied batch has a durable
operation ID on its classification runs, so crash reconciliation cannot claim
a concurrent publisher's result. Delete an assignment only when its task and
classification IDs still match the journal. This preserves any replacement
published later. Restore the saved `domain` and `category` values for those
tasks. Preserve classification runs as audit history. Re-run status, API, and
browser checks against staging before using the same procedure for a larger
cohort.

If the rollback corrects a bad model decision, rerun those IDs through the
explicit correction command. A broad rerun may reuse the retained accepted
classification run and restore the same decision.

```bash
jq -sr \
  '(["task_id", "classification_id"] | @csv),
   ([.[] | if .type == "batch_classified" or .type == "batch" then
       .report.tasks[] | select(.status == "accepted")
       | select(.classification_id != null)
       | {task_id, classification_id}
     elif .type == "batch_reconciled" then
       .accepted_classifications[]
     else empty end]
    | unique_by(.task_id, .classification_id)[]
    | [.task_id, .classification_id]
    | @csv)' \
  "$TAXONOMY_EVIDENCE_DIR/canary.jsonl" \
  >"$TAXONOMY_EVIDENCE_DIR/canary-assignment-ids.csv"
```

For an application stage that recovered a commit without its batch report,
export from its recorded operation IDs instead; this includes the recovered rows.

```bash
jq -sr '(["operation_id"] | @csv),
  (.[] | select(.type == "started") | [.operation_id] | @csv)' \
  "$TAXONOMY_EVIDENCE_DIR/canary.jsonl" \
  >"$TAXONOMY_EVIDENCE_DIR/canary-operation-ids.csv"
```

Run the export statements below in one `psql` session on the application
database; they share a temporary operation table.

```sql
CREATE TEMP TABLE taxonomy_canary_operations (operation_id uuid PRIMARY KEY);
\copy taxonomy_canary_operations FROM '<canary-operation-ids.csv>' CSV HEADER
\copy (SELECT run.task_id, run.classification_id FROM task_taxonomy_classification_runs AS run JOIN taxonomy_canary_operations AS operation ON operation.operation_id = run.rollout_operation_id WHERE run.status = 'accepted') TO '<canary-assignment-ids.csv>' CSV HEADER
```

```sql
BEGIN;
CREATE TEMP TABLE taxonomy_rollback_assignments (
  task_id uuid,
  classification_id uuid,
  PRIMARY KEY (task_id, classification_id)
);
CREATE TEMP TABLE taxonomy_legacy_restore (
  task_id uuid PRIMARY KEY,
  domain text,
  category text
);
\copy taxonomy_rollback_assignments FROM '<canary-assignment-ids.csv>' CSV HEADER
\copy taxonomy_legacy_restore FROM '<legacy-scalars.csv>' CSV HEADER
CREATE TEMP TABLE taxonomy_rollback_tasks AS
SELECT rollback.task_id
FROM taxonomy_rollback_assignments AS rollback
LEFT JOIN task_taxonomy_assignments AS current
  ON current.task_id = rollback.task_id
 AND current.taxonomy_version = 'v1'
GROUP BY rollback.task_id
HAVING array_agg(DISTINCT rollback.classification_id ORDER BY rollback.classification_id)
     = array_agg(DISTINCT current.classification_id ORDER BY current.classification_id);
DELETE FROM task_taxonomy_assignments AS assignment
USING taxonomy_rollback_assignments AS rollback,
      taxonomy_rollback_tasks AS eligible
WHERE assignment.task_id = rollback.task_id
  AND assignment.classification_id = rollback.classification_id
  AND assignment.task_id = eligible.task_id
  AND assignment.taxonomy_version = 'v1';
UPDATE tasks AS task
SET domain = restore.domain, category = restore.category
FROM taxonomy_legacy_restore AS restore, taxonomy_rollback_tasks AS eligible
WHERE task.task_id = restore.task_id
  AND task.task_id = eligible.task_id;
COMMIT;
```

## Deterministic dry run

The dry run samples current publications with a stable seed. It selects at most
one seeded task from each current benchmark before filling the remaining sample
from current tasks. It writes per-task evidence digests, decisions, confidence,
model route, fallback reason, request identifiers, tokens, and cost to the
report without writing classification runs, assignments, or scalar projections.
The journal freezes the ordered sample once. The command consumes it in
`--batch-size` pages. Each completed page records its task-level result before
provider postflight, so a resumed command does not classify the same accepted
page again.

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

`--concurrency` bounds both evidence materialization and classification. A
spend stop prevents new decisions after recorded costs reach the threshold;
already-started decisions can finish beyond it. The exact response cost is
known only after each call completes. The dedicated provider key's hard cap
remains the external limit in provider mode.
The command refuses a batch when the key's reported remaining hard cap exceeds
the remaining `--max-cost-usd` budget. Response cost can appear before the key
usage endpoint reflects it. If that blocks a later batch, wait for key usage to
settle and rerun the same command. If the difference persists, inspect the
journal and key usage, then lower the dedicated key's hard cap to fit the
remaining application budget before retrying. Do not acknowledge an accounting
block merely to bypass the cap check.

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
retryable provider-wide rate limit or evidence-storage failure. An ambiguous
transport failure exits `7` because its provider cost is unknown. Honor the
journal's `retry_after_seconds` value, then fix shared evidence, storage,
accounting, or classifier failures before retrying unresolved work. The command
replays decisions completed before a retryable batch failure and persists them
without another model call. The next invocation adds provider usage that
settled after the failure to the journal. The cumulative charge uses the greater
of total provider-observed usage and total per-response cost, without charging
late provider settlement twice.

An apply invocation stops after any unresolved batch so it cannot immediately
pay for the same failed tasks again. Accepted and concurrently assigned tasks
consume `--max-tasks`; unresolved attempts do not. A resumed command retries
prior unresolved tasks before fresh worklist tasks when `--retry-unresolved` is
enabled, leaving room within a capped canary to resolve failures. An apply
journal freezes the full eligible scope while `--max-tasks` caps accepted work.
After correcting the shared cause, use the same command and report path with
`--retry-unresolved` enabled. Frozen task IDs remain eligible if their current
or historical publication status changes before they are processed.

The journal atomically records `batch_started` before model calls, a classified
checkpoint after the database transaction commits, and a terminal record after
provider postflight. A restart uses the classified checkpoint when present and
otherwise reconciles current assignments relative to the assignment IDs
captured before model calls, plus the dedicated key's usage delta. Accepted
assignments are never published when either route's cost is unknown. The
session advisory lock uses a pinned connection without holding a database
transaction open. A heartbeat cancels in-flight batch work if that connection
is lost. The CLI rolls back before releasing the lock on every exit. The command
exits `7` when provider metadata is unavailable, usage moved backwards, the
reset policy changed, or cost cannot be proved. The block persists across
command invocations. Reconcile the dedicated key's provider usage and the status
output's `unknown_cost_runs`, then rerun the same command with the blocked batch
number shown by the CLI, for example `--acknowledge-accounting-block 7`. The
acknowledgement applies only to that batch. Do not retain it in a generic retry
wrapper. Do not delete or
recreate the report to bypass the block.

Each batch materializes evidence in a temporary directory that is removed when
the batch closes, so the full rollout does not retain the complete downloaded
corpus on the operator host.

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

A new registry term leaves the tasks already labelled as they are until their dataset is
published again, which asks every task in it once more under the new classifier version.
To offer the term sooner to the tasks it was added for, name them all in one command, one
`--task-id` each, with `--max-tasks` and `--batch-size` both at least the number of tasks,
or the command refuses to start. Both `--budget-mode provider` (capped key) and
`--budget-mode application` (with `--budget-ledger` and `--total-cost-usd`, including through
the gateway) accept `--task-id` with `--apply`. Each new correction stage in application mode
records its own response-reuse namespace in its report header, so it calls the provider fresh
instead of replaying earlier stages' cached answers while retaining same-stage resume and
cumulative spend accounting.

## Forks

Forks and contributed drafts are outside this rollout: they have no canonical dataset
membership, so backfill never selects them, correction refuses them, and the
completion proof never counts them. A fork inherits its parent's labels when it is
made (`okf/datasets/dataset-taxonomy-publication.md`). Forks made earlier, and versions
pushed over them, take theirs from this command, which calls no classifier, spends
nothing and is safe to re-run:

```bash
uv run ge-ingest fork-taxonomy-backfill --as-user dev-admin          # reports only
uv run ge-ingest fork-taxonomy-backfill --as-user dev-admin --apply
```

It runs in one transaction, which with `--apply` first locks the row of every selected
task that has a source and the member rows and task keys its label triggers rewrite
(`lock_task_writes`, 2026-12-05), and prints `applied`, `selected` and `skipped`, plus one
`skipped_task_id` for each task whose source has no valid labels. Since 2026-12-06
(STA-485) it rechecks the selected tasks under that lock, and one labelled after its read
keeps those labels and is skipped the same way. Since STA-1409 (2026-12-22), after labelling
any forks under `--apply`, it refreshes affected public listings and marks affected app
Analyze boards once (`mark_taxonomy_boards`), as `controlled-taxonomy-backfill --apply` does
after its group loop. Each `--apply` selects only tasks still
unlabelled, and one read before its source waits for the next run, so repeat it until
`selected` equals `skipped`, which means the last run labelled nothing.

## Completion proof

```bash
set -o pipefail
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
