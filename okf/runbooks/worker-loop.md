---
type: runbook
title: "Runbook: Task Execution through the Internal Worker Queue"
description: "Operational workflow for executing tasks through the platform worker queue, monitoring lease acquisition, and ingesting trial evidence."
resource: "services/worker/src/ge_worker/main.py"
tags:
  - runbook
  - worker-queue
  - job-submission
  - trial-execution
  - postgres-lease
timestamp: "2026-08-29T12:00:00Z"
status: stable
sources:
  - ".notes/runbooks/worker-loop.md"
  - ".notes/running/note.md"
verified:
  by: "tool:ge-okf-validator"
  at: "2026-08-29T12:00:00Z"
  method: "automated-schema-check"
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
---

# Runbook: Task Execution through the Internal Worker Queue

## Purpose

This runbook guides operators and developers through submitting, monitoring, and debugging evaluation jobs executed via the internal worker loop (`services/worker/src/ge_worker/`).

## Execution Architecture Flow

```
[ Developer / API ]
        |
        v  (Submit Job)
[ PostgreSQL Job Queue ] <--- (Poll / Acquire Lease) --- [ ge-worker Daemon ]
                                                                 |
                                                                 +---> Materialize Task Bundle from CAS
                                                                 +---> Launch Sandbox Container
                                                                 +---> Stream Trajectory (SSE)
                                                                 +---> Run Verifier
                                                                 +---> Write Trial Evidence & CTRF
```

## Step-by-Step Operator Guide

### 1. Start Local Worker Daemon
Ensure database and local services are healthy:

```bash
# Start local PostgreSQL and Worker
mise run dev
# OR run worker directly in debug mode
uv run -m ge_worker.main --concurrency 4 --log-level debug
```

### 2. Submit a Task Run via CLI
Enqueue an evaluation trial against a target task:

```bash
uv run ge job-submit task-apex-001 \
  --agent grok-build \
  --model openrouter/stealth/ox-alpha \
  --runner local
```

The CLI outputs a unique `job_id` (e.g. `8bedb05f-14f5-492c-9efa-d3aa75e6e7be`).

### 3. Inspect Live Execution & Streaming Logs
Monitor the trial live from the terminal:

```bash
# Stream execution trajectory in real time
uv run ge stream <job_id>
```

### 4. Inspect Completed Trial Evidence
Once execution completes, inspect the trial summary and verified evidence:

```bash
# View structured trial results
uv run ge trial-inspect <trial_id> --format json
```

Key fields in the output:
- `status`: `COMPLETED` | `FAILED` | `TIMED_OUT`
- `reward`: Floating point reward (typically `0.0` or `1.0`)
- `total_steps`: Number of interaction turns executed by the agent
- `artifacts_digest`: CAS digest of captured execution files

## Troubleshooting Common Failure Modes

1. **Stale Lease**: If a worker crashes, the lease timeout (default 300s) expires, allowing other healthy workers to claim the job automatically.
2. **Missing CAS Bundle**: If the worker fails with `DigestNotFound in CAS`, re-run the dataset import workflow for the parent dataset.
3. **LLM Provider Rate Limits**: In case of `HTTP 429` from model providers, check Temporal stage-aware retry logs in the Temporal Web UI (`http://localhost:8233`).
