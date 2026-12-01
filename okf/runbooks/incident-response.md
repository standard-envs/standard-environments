---
type: runbook
title: "Incident response"
description: "Triage and contain a suspected credential or access incident, preserve evidence, coordinate notice and verify recovery."
status: draft
timestamp: "2026-12-01T06:45:00Z"
tags: [security, incidents, operations]
sources:
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/cli.py"
related:
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/workos-identity-lifecycle.md"
  - "okf/runbooks/platform-gateway-cloud-run.md"
  - "okf/runbooks/relay-operations.md"
  - "okf/runbooks/main-vm.md"
  - "okf/runbooks/temporal-server.md"
  - "okf/runbooks/aikido-findings.md"
depends_on: []
implements: []
supersedes: []
---

# Incident response

Open a restricted incident record when a report or alert gives a credible reason to suspect
unauthorized access, credential exposure, or tampering with jobs or evidence. Examples include
an unfamiliar session or key, unexpected provider usage, a signer or relay alert, or a dependency
finding with evidence of exposure. Record what was observed and keep confirmed facts separate
from hypotheses.

## Start the incident

1. Record an incident ID, the first known event and detection time in UTC, the reporter or alert
   source, affected environments, and known credential, account, job and deployment IDs.
2. The responding operator records who is acting as incident lead, who can take over, and who
   owns the affected service or customer. The lead assigns containment and evidence work, keeps
   the timeline, and approves recovery. Named leads, backups and the public reporting route await
   confirmation on [STA-103](https://linear.app/standard-environments/issue/STA-103/write-the-incident-response-runbook).
3. Use an administrative identity outside the suspected scope. If platform access is in doubt,
   use the provider's authorized administrative path. Store case material in the restricted
   record and use its ID in general support or deployment channels.

## Contain access and execution

Record the authorized operator, target, UTC time, result, and verification for each action.
Capture identifiers and audit references first when time permits. If abuse is ongoing, contain
it immediately and reconstruct the earlier timeline from retained evidence.

| Scope | Containment and verification |
| --- | --- |
| WorkOS session or GE account | The identity operator [lists and revokes affected WorkOS sessions](https://workos.com/docs/reference/authkit/session). Correlate the WorkOS subject with the GE account ID through its existing identity mapping. Check the deployed revocation behavior against [WorkOS identity lifecycle](workos-identity-lifecycle.md), and verify that the affected session receives 401 on `GET /identity/current`. If an issued token still works, escalate to the incident lead and keep account containment open. GE recognizes inactive accounts but has no shipped operator suspension action. Track API keys separately and check open streams and running jobs. |
| GE API key or saved provider key | Revoke the GE key in Settings → API keys or through the operator's `ge-ingest users api-key revoke` path. Record the key prefix and [API-key audit event](workos-identity-lifecycle.md#api-key-audit-2026-10-08). Revoke the saved provider credential at its provider and in GE when affected. Check the provider and gateway for calls made after revocation. |
| Jobs, plugins, or a lane | Request cancellation for affected jobs through the normal owner or operator job action. If a lane needs containment, the Runtime operator scopes the dispatch stop or drain to the affected deployment and keeps the cancellation path available. Confirm termination in GE and in the provider, and verify that job-scoped gateway authority is revoked. Use [Temporal job operations](temporal-server.md#operating-jobs) and the [main-VM cutover and rollback](main-vm.md#5-cut-over-from-the-laptop) for their documented controls. The shared incident safe-mode switch remains open under TM-33. |
| Platform gateway | Follow [Rotate or tear down](platform-gateway-cloud-run.md#6-rotate-or-tear-down) for the affected master or provider key and its revision rollout. Check downstream virtual and job keys separately. Verify the receiving revision and provider-side revocation. |
| GCP service account or KMS access | The Cloud operator inventories affected bindings and workloads, then uses [Google IAM key disablement](https://docs.cloud.google.com/iam/docs/keys-disable-enable) and [rotation guidance](https://docs.cloud.google.com/iam/docs/best-practices-for-managing-service-account-keys#rotate-service-account-keys-to-reduce-security-risk-caused-by-leaked-keys) for a leaked service-account key. Disabling a key leaves already issued short-lived credentials valid. If those are compromised, escalate account containment to the Cloud operator because it disrupts dependent workloads. Record Secret Manager and KMS access from Cloud Audit Logs. A GE-specific KMS compromise and recovery procedure remains open. |
| WorkOS application API key or GitHub App signing key | Use the [WorkOS key management entry point](https://workos.com/docs/reference/api-authentication) or the [GitHub App private-key procedure](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/managing-private-keys-for-github-apps). The service owner confirms which deployed consumers need the replacement and verifies their reload. A GE-specific rotation and issued-token invalidation procedure remains open for both integrations. |
| Runner publication or Temporal client credentials | The Runtime operator uses [runner publication trust](main-vm.md#generate-runner-publication-trust-2026-10-02) to identify the signer and verification trust, then follows [Rotate trust](../../infra/beast/runner-publications.md#rotate-trust). The Temporal operator uses [Hosted Temporal Server](temporal-server.md) to inventory the trust and client deployment. A dedicated Temporal compromise and certificate cutover procedure remains open. |
| Relay connector | Follow [Leaked or stuck connector](relay-operations.md#leaked-or-stuck-connector) to revoke the endpoint and its secrets. Verify old login rejection and reconcile gateway deployments that the revoke left attached. |
| Vulnerable dependency | Follow the [Aikido findings runbook](aikido-findings.md) for affected versions, pins, and verification. Use this incident record as well when there is evidence of exposure or unauthorized activity. |

## Preserve evidence and scope the impact

- Export the relevant UTC window with query filters and request or event IDs. Use [main-VM Cloud
  Logging](main-vm.md#6-logs-and-access), WorkOS session and event history, GE API-key audit rows,
  Temporal workflow history, Batch job and artifact references, and provider or gateway call
  and usage records as applicable. Check Cloud Audit Logs for IAM, Secret Manager, KMS and storage
  events. Record any missing log category or retention gap rather than inferring no access.
- Keep original exports, their source, collection time, hash, and custodian in restricted
  storage. Put redacted excerpts in the incident record. Record secret versions and key prefixes
  rather than secret material, bearer tokens or private keys.
- Reconstruct affected accounts, jobs, objects, deployments and time windows. Identify what was
  observed, what the credential could reach, and which access remains uncertain.

## Coordinate customer notification

The incident lead brings in the responsible customer owner and legal or privacy contact as soon
as customer data or service impact is plausible. They determine applicable contractual or legal
deadlines, recipients, and approval. Record that determination, the next update time, and who
owns it. Base notices on verified facts and identify open questions. Include the affected
service, known time window and impact, completed containment, any customer action, and the time
of the next update. Record what was approved and sent in the restricted incident record.

## Recover and close

1. Verify revoked access and old keys are refused. Confirm affected jobs are terminal in both GE
   and their provider, audit records are retained, and the replacement credential serves only the
   intended revisions. Run a bounded canary with the service owner before restoring launches.
2. The incident lead records the restoration decision and who verified it. Keep customer updates
   on the recorded schedule until the impact and recovery status are settled.
3. Write the post-incident record with the UTC timeline, root cause and contributing controls,
   confirmed impact and uncertainty, containment and recovery proof, and follow-up owners and
   due dates. Track remaining gaps under TM-33. Record a yearly drill using a test credential
   and measure the time from first action to verified revocation and replacement.
