---
type: research
title: "OKF Freshness Triage — 2026-09-05"
description: "Disposition, owner areas, and verification tasks for the 2026-09-05 freshness baseline."
tags: [okf, freshness, evidence]
timestamp: "2026-09-05T18:52:34Z"
status: draft
---

# OKF Freshness Triage — 2026-09-05

## Baseline and disposition

The baseline at `0703f338` reports 27 warning entries: eight source-drift findings,
17 dependency propagation entries, one upcoming expiry, and one missing verification
assertion. Entries are not necessarily distinct defects. No external services were
queried for this reconciliation, and no historical timestamp was refreshed merely
to reduce the count.

| Finding / affected concept | Owner area | Disposition and next verification task |
| --- | --- | --- |
| `adr-0002-content-addressed-task-store` source drift | Storage | Historical decision retained with a current status note. Inspect full write-once, materialization, and evidence paths against the ADR before recording a new verification assertion. |
| `content-addressed-storage` source drift | Storage | Corrected the concrete GCS key layout from `_key_for`; full copy-on-write and corruption guarantees remain to be checked against storage and task-edit tests. Timestamp intentionally retained. |
| `adr-0003-provider-neutral-model-gateway` source drift | Model routing | Added a dated note separating catalog/route and metering ports. Reconcile the entire historical interface vocabulary against the ports and registry before updating its verification metadata. |
| `dataset-loading-pipeline` source drift | Dataset ingestion | Checked registered workflow stages and documented the default-off image child gate. Recount catalog/admission evidence on beast before refreshing the historical operational inventory. |
| `gcp-control-plane` source drift | Infrastructure | Preserve the 2026-09-05 deployment observations as recorded evidence. Compare current Terraform and service wiring with that record; perform the still-pending restore drill before claiming recovery proof. |
| `cloud-sql-database-cutover` source drift | Infrastructure | Preserve retained cutover results. Review changed migration/verification scripts and run their isolated rehearsal before renewing the runbook's verification assertion. Do not re-run a production cutover to clear a warning. |
| `oidc-byok-vaulting` source drift | Credentials | Reconciled factory, file store, credential model, and refresh service; corrected the implied encrypted/KMS vault and renewed only source-inspection evidence. Refresh transaction races remain private Ticket 174 work. |
| `worker-loop` source drift | Execution | Reconciled startup, settings, leases, recovery, and actual CLI surface; removed nonexistent CLI flags and blanket Temporal retry guidance. Source-inspection evidence renewed; no worker launched. |
| `security-threat-model` upcoming expiry | Security | Review outstanding risk owners and accepted-risk dates before the document's existing deadline. Do not extend the deadline as part of housekeeping; deployed controls require separate evidence. |
| `isolated-worktree-dev-stack` missing verification | Developer experience | Historical local-port/shared-DB recipe lacks a verification assertion. Rehearse the current Cloud SQL-connected worktree setup without altering other stacks, then update this runbook and its verification metadata. |

## Propagated warnings

The 17 baseline propagation entries have no independent verification action:
resolve or qualify their upstream claim, then rerun the report. Do not refresh the
consumer's timestamp to hide an upstream warning. Duplicate `depends_on` and
`implements` edges are separate report entries.

- Storage ADR: storage architecture (two edges), dataset-manifest schema (two).
- Gateway ADR: relay/gateway/refresh ADRs; harness architecture (two), vault
  architecture (two), platform gateway, self-hosted relay, and agent-roster schema
  (two).
- Storage architecture: control-plane architecture.
- Control-plane architecture: Cloud SQL cutover runbook.

## Additional corrected claims

Temporal's overview now distinguishes registered dataset/image workflows from the
ordinary PostgreSQL evaluation queue. The harness page points to registry and
retained proof authority instead of an outdated universal roster. A new submission
concept explains logical attempt slots versus physical execution lineage.

This record is a triage ledger, not a CI suppression file. The current JSON report
remains authoritative for which warnings are still present. Baseline comparison
prevents new warning identities, while critical-flow impact checks govern edits
within already-warned concepts. See [maintenance](../architectures/knowledge-integrity.md).
