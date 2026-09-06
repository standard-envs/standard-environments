---
type: runbook
title: "Task Execution through the Internal Worker Queue"
description: "Operational workflow for executing tasks through the platform worker queue, monitoring lease acquisition, and ingesting trial evidence."
resource: "services/worker/src/ge_worker/main.py"
tags:
  - runbook
  - worker-queue
  - job-submission
  - trial-execution
  - postgres-lease
timestamp: "2026-09-05T18:49:04Z"
status: stable
sources:
  - ".notes/runbooks/worker-loop.md"
  - ".notes/running/note.md"
verified:
  by: "process:okf-source-reconciliation"
  at: "2026-09-05T18:49:04Z"
  method: "source-inspection; runtime not re-executed"
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/temporal-orchestration.md"
  - "okf/schemas/task-toml.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
implements:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
supersedes:
  - ".notes/runbooks/worker-loop.md"
covers:
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "services/worker/src/ge_worker/*.py"
---

# Task Execution through the Internal Worker Queue

## Implemented path (source checked 2026-09-05)

`JobSubmission` rows in PostgreSQL are claimed by `ge_worker` under expiring
leases. The current lease holder must present its token when acknowledging work.
The external runner handle is persisted so worker recovery resumes polling
instead of blindly launching a second job. Result ingestion is idempotent.

```text
API submission -> PostgreSQL lease -> worker -> JobRunner -> Harbor
                                      |                       |
                                      +<-- retained output ---+
                                      -> ingest trials/rewards -> terminal job
```

The runner selects local Docker or GCP Batch through configured adapters.
The disabled [AWS lane](../architectures/aws-batch.md) adds separate acquisition,
dispatch and polling; its live acceptance remains pending. Harbor
owns task execution and grading; the worker owns durable coordination. Run-group
retries retain the original physical execution and link its replacement.

The local runner persists job configuration, a durable handle, and Harbor output
so status and collection survive a worker restart. The GCP Batch VM runner
materializes the phase manifest and task inputs, builds the credential/model
route specification, and invokes the same local Harbor adapter. It removes role
secrets before publishing output artifacts and a phase completion record.

## Start and inspect

Use the [isolated development stack runbook](isolated-worktree-dev-stack.md)
for environment, database, and port selection before starting services. The worker
entrypoint reads settings from the environment, not `--concurrency` or
`--log-level` command-line flags:

```bash
uv run python -m ge_worker.main
```

Before claiming work it checks schema currency and verifier image parity.
The local ingestion CLI exposes `ge-ingest job-submit`; consult its `--help`
for current submission arguments. The web run detail links an exact job using
`/tasks/<task-id>?job=<job-id>` and exposes retained evidence and failure stage.

## Recovery and diagnosis

- A default lease lasts 300 seconds (`WorkerSettings.lease_seconds`); expired
  leases are reclaimable. Graceful shutdown lets the current tick finish and
  closes clients; it does not deliberately kill every external Harbor process.
- Missing task bytes or incompatible schema require fixing the authoritative
  artifact or migration state before retrying.
- Capacity, credential, agent, and verifier failures must retain their structured
  stage and reason. Consult job/provider evidence rather than interpreting a
  queue status as proof that a model was reached.
- Ordinary job retries are diagnosed through the worker and persisted lineage.
  Temporal Web is for the workflows actually registered with Temporal.

## Evidence limits

These procedures were reconciled against worker startup, settings, and store
source on 2026-09-05. No worker was started for this documentation change.
[Outcome classification](../architectures/run-outcome-classification.md)
describes why a terminal job is not sufficient evidence of a valid score.
