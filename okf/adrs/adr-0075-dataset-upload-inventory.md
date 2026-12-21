---
type: adr
title: "ADR-0075: Recover dataset uploads from live GCS generations"
description: "Reuse verified objects across registered attempts at the same envelope."
resource: "services/api/src/ge_api/services/dataset_upload_inventory.py"
tags: [adr, datasets, storage]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/api/src/ge_api/services/dataset_upload_inventory.py"
  - "services/api/src/ge_api/services/dataset_cas_generation_proofs.py"
  - "services/api/src/ge_api/db/tables/dataset_pipelines.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_predecessor.py"
related:
  - "okf/architectures/dataset-loading-pipeline.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1117"
---

# ADR-0075: Recover dataset uploads from live GCS generations

A worker can lose a PUT response or stop after most of a dataset has reached
GCS. Repeating the full import copies those files to scratch storage again.

## Decision

After preflight, link the run to the bucket namespace and authenticated
manifest digest. Declare one row per object digest before transferring data.
The retained envelope supplies the source by digest. Its layer manifests
bind paths, modes and dependencies. No row refers to an attempt's scratch space.

Checkpoint successful transfers in batches outside the publication transaction.
When a worker returns, look up every declared key, including keys with no receipt.
Check its size and live generation against the existing SHA-256 proofs.
Verify any unknown generation by a conditional read. The worker drops missing keys from the
reusable set and stages each from the retained envelope. A wrong size or digest refuses publication.

## Consequences

An interrupted batch can lose progress counters. Live verification recovers
the writes. A cold retry can read every previously transferred object.
The worker still checks task semantics, admission and the complete sparse
inventory before publication. A receipt alone cannot authorize publication.

App-bearing manifests rebuild their component snapshots and submit all objects
through the full upload path. GCS can still deduplicate those writes. A transfer
exception can still stop the current pass. [STA-1119](https://linear.app/standard-environments/issue/STA-1119)
covers independent retries and [STA-1120](https://linear.app/standard-environments/issue/STA-1120)
covers finalization and lost workflow acknowledgements.

Apply the migration before starting the new worker. Legacy runs need no
backfill. Rolling back the worker first allows both inventory tables to be
dropped without modifying canonical publications, run history or stored bytes.
