---
type: adr
title: "ADR-0078: Resume interrupted uploads from a retained envelope"
description: "Release the dataset slot during backoff and start one successor for the same manifest."
resource: "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
tags: [adr, datasets, storage]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
  - "services/api/src/ge_api/services/dataset_pipelines.py"
  - "services/api/src/ge_api/services/dataset_upload_inventory.py"
  - "packages/ge-core/src/ge_core/adapters/gcs_upload_window.py"
related:
  - "okf/adrs/adr-0076-independent-dataset-transfers.md"
  - "okf/adrs/adr-0077-dataset-publication-commit.md"
  - "okf/architectures/dataset-loading-pipeline.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1112"
---

# ADR-0078: Resume interrupted uploads from a retained envelope

A connection outage can outlast a worker deployment. Holding an active
publish open throughout the outage prevents that deployment and occupies
the definition's single active slot.

## Decision

After the independent upload passes, close a deferred attempt as failed.
Record its due time and start a child timer that survives parent closure.
The first wait lasts two to four minutes. Subsequent waits add up to
one hour of jitter to the two-minute minimum. Timers consume no upload slot.

The timer and the operator command lock the same failed row. One unique
successor owns the next attempt. A duplicate request can redeliver a
queued start under its existing workflow ID. Check the requester, current
definition digest and latest run before creating a successor. A cancellation
clears the schedule. A new run supersedes an old schedule.

Retain the first envelope, manifest, admission, taxonomy and predecessor
decision. Resume directly at publish. The worker checks current authority
and the input again before accepting stored evidence. Verification, image
handling, replay and cleanup still follow publication.

## Consequences

Keep the envelope available until the chain finishes. Older runs without
a definition digest need a fresh start. Transport failures can retry
indefinitely. Stable validation failures stop. A wakeup after cancellation
or drift cannot create a new publication. The upload window adapts within
the configured limit. A summary of the inventory follows each checkpoint.
