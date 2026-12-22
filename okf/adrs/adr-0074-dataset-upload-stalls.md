---
type: adr
title: "ADR-0074: Alert on a minute without upload progress"
description: "Send an active dataset upload's first missed deadline to the monitored API log."
resource: "services/api/src/ge_api/services/dataset_upload_alerts.py"
tags: [adr, datasets, monitoring]
status: stable
timestamp: "2026-12-21"
sources:
  - "services/api/src/ge_api/services/dataset_upload_alerts.py"
  - "services/api/src/ge_api/services/harbor_dataset_publish.py"
  - "packages/ge-core/src/ge_core/publish_progress.py"
  - "services/api/src/ge_api/main.py"
related:
  - "okf/architectures/dataset-loading-pipeline.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1114"
---

# ADR-0074: Alert on a minute without upload progress

TestPrism run `032bd3ce` kept sending Temporal heartbeats during hours of
failed uploads. [STA-1114](https://linear.app/standard-environments/issue/STA-1114)
asks for a warning while the activity can still report what it is doing.

## Decision

Start a one-minute deadline when a pipeline run enters `object_upload`.
Each increase in completed files renews it. On expiry, report once and
wait for a file receipt or the end of the attempt. No timer reads the database.

The monitored container logs exclude the Beast worker. Keep a local warning
and send the event through PostgreSQL to the API's existing listener. Each
connected API replica logs the stall at CRITICAL and recovery or shutdown at
INFO. The notice carries only the run UUID, manifest digest, counts, time
and state. Delivery uses a separate transaction so it cannot commit or
roll back a publication.

## Consequences

A file that takes over a minute can trigger a warning during a healthy transfer.
The worker retains the active stall on the run in the notification transaction.
The API reads active stalls at startup and reconnect. This can repeat a
warning. A lost connection can still hide a stall that ended while offline. Consult the worker log to confirm the
outcome. Alert delivery follows the existing five-minute notification rate
limit for critical lines. The activity heartbeat timeout still covers a dead
worker. File counts describe the current attempt, including repeated paths.
