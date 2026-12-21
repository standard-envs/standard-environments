---
type: adr
title: "ADR-0077: Commit the dataset publication and run link together"
description: "Verify live inventory before publication and recover a committed run after a lost acknowledgement."
resource: "services/api/src/ge_api/services/harbor_dataset_publish.py"
tags: [adr, datasets, storage]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - "services/api/src/ge_api/services/dataset_upload_inventory.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
related:
  - "okf/adrs/adr-0076-independent-dataset-transfers.md"
  - "okf/architectures/dataset-loading-pipeline.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1120"
---

# ADR-0077: Commit the dataset publication and run link together

A transfer receipt can outlive its storage generation. A publication can
also commit just before Temporal loses the worker's response. Looking up
the latest import for a manifest can return another run's outcome.

## Decision

For a registered streaming upload, compare the declaration with the
authenticated manifest and the fresh receipts with the work sent. Check
every dependency and the header against live storage. Use conditional reads
for generations without a SHA-256 proof. Defer missing data and retry a
generation change during verification. Refuse a stable integrity conflict.
Leave the previous version current throughout these checks.

For new publications and license changes, lock and classify again. Exact
duplicates skip the second classification. Commit the canonical
writes, the receipt and the run's publication ID together. The final run
update checks requester, manifest, cancellation, completion and any existing
link. A failed update rolls back the transaction. Duplicate and license-only
receipts use the same rule. Registered streaming imports check these
shortcuts first and repair only missing dependencies or a missing header.
They repeat verification after repair. The standalone CLI has no run to link.

On activity retry, repeat admission, taxonomy and administrator checks.
Recover the ID only from a matching run and successful receipt. Keep the
workflow's separate verification, image workflow ID and mandatory replay.
License updates retain the original canonical manifest digest.

## Consequences

Cold verification can read the entire dataset once. Subsequent attempts
reuse exact bucket, digest and generation proofs. Storage can still change
after the final observation. PostgreSQL cannot lock a GCS object.
No schema or workflow history migration is required.
