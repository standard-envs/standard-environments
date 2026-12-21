---
type: adr
title: "ADR-0076: Schedule registered dataset transfers by digest"
description: "Bound temporary files, finish independent uploads and persist the exact retry set."
resource: "services/api/src/ge_api/services/dataset_transfers.py"
tags: [adr, datasets, storage]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/api/src/ge_api/services/dataset_transfers.py"
  - "services/api/src/ge_api/services/dataset_upload_inventory.py"
  - "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - "services/api/src/ge_api/services/harbor_dataset_import.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
related:
  - "okf/adrs/adr-0075-dataset-upload-inventory.md"
  - "okf/architectures/dataset-loading-pipeline.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1119"
---

# ADR-0076: Schedule registered dataset transfers by digest

On December 21 a failed GCS connection on TestPrism could cancel other
uploads and restart publication. The manifest already identifies each unique
file and layer. Use that list as the work queue for registered GCS imports.

## Decision

Validate the envelope first. Retain task metadata and discard each validated
tree before copying the next one. Apply the same component checks to every
app-bearing attempt. After preflight, a worker stages one object from the
open envelope, verifies its size and digest, uploads it and removes the copy.
The header uses the same transfer budget. It is outside the object inventory
and is submitted conditionally on each attempt.

Claim batches of up to 500 digests with a token and ten-minute expiry. This
matches the dataset activity heartbeat timeout. Skip busy and future-due
entries. A worker can start another batch while a previous upload is pending.
Only the current token can settle its receipts, record errors and release
unused claims. An expired lease can cause a repeated conditional write.

Run a first pass over all eligible objects before retrying transport failures.
Use the adapter's four attempts in total with full jitter up to 50, 100 and
200 ms between passes. Each GCS operation gets one attempt during a transfer.
Keep digest order in the result and manifest order for task indexing.
Mismatched receipts refuse publication. Cancellation drains workers and
checkpoints interrupted batches. A lost batch is recovered from live generations.

## Consequences

Exhausted transient errors retain their exception class and a two-minute due
time. The activity requests the same delay from Temporal and still uses the
existing finite workflow retry policy. [STA-1123](https://linear.app/standard-environments/issue/STA-1123)
covers longer recovery outside an active workflow. A missing receipt or held
claim prevents a partial commit. Local stores, standalone imports, dry runs
and replay keep their prior behavior.
