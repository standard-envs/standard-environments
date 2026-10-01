---
type: runbook
title: "Hosted Temporal Server"
description: "Install, upgrade, reach, and recover the self-hosted Temporal server that runs every job workflow."
resource: "infra/temporal/provision.sh"
tags:
  - runbook
  - temporal
  - gcp
  - cloud-sql
timestamp: "2026-10-02T03:30:00Z"
status: stable
sources:
  - "infra/temporal/README.md"
  - resource: "infra/control-plane/modules/temporal-server/main.tf"
verified:
  by: "claude/main-vm-2-infra"
  at: "2026-10-02T03:30:00Z"
  method: "tls.sh key identifiers (2026-10-02): new paragraph on the explicit subjectKeyIdentifier/authorityKeyIdentifier and the OpenSSL 4 cause; read against infra/temporal/tls.sh (leaf extensions and the CA's -addext); test_temporal_tls_script red under OpenSSL 4.0.3 before, green after."
  details: "Earlier: PR 525 review (2026-09-28): client-secret writes certificate and key as one version of <prefix>-client-<name>. Earlier: Main VM layer 2 (2026-09-28): the frontend also admits the main VM's peered app subnet on 7233 (allowed_client_cidrs), and tls.sh client-secret mints a deployed host's pair straight into Secret Manager; read against modules/temporal-server, dev/temporal.tf, network_app.tf and infra/temporal/tls.sh; test_temporal_tls_script (client-secret red then green) and terraform test (5 runs) pass. Earlier: mTLS and tailnet (2026-09-27): the frontend requires a client certificate from the CA tls.sh keeps in ge-dev-temporal-tls-*; provision.sh places the server material, passes TLS to the local CLI and loads tailnet.nft so the tailnet reaches 7233 alone; verified live: a certificate-less client gets 'tls: certificate required', plaintext is dropped, a minted client describes ge-dev, the UI lists namespaces through TLS, and the tailnet sees 7233 open with 22/6933/7243/8080 closed; tls.sh and Terraform tests red then green; live e2e on 2026-09-27 from this worktree over the tailnet (ge-temporal:7233) with per-process client certificates, a disposable copy of ge-dev-pg migrated to 0a0bcd627c72 and namespace ge-e2e (both deleted after): gcpbatch job SUCCEEDED with one agent and one grader Batch job; docker job SUCCEEDED on the host queue; a job cancelled before capacity and one cancelled with its agent VM RUNNING both ended CANCELLED (agent Batch job CANCELLED, no grader); SIGKILL of the worker while the agent was SCHEDULED, then restart, ended SUCCEEDED attempts=1 with one Batch pair; all eight housekeeping Schedules ran through the server's system worker. A second docker task failed on a missing local verifier base image (environment, not the change). Earlier: PR 503 review (2026-09-27): provision.sh restarts the Cloud SQL proxy only when a file changed or the proxy is down, because temporal-server Requires= it and a restart took the server with it; verified live on ge-dev-temporal (a no-change run moved ActiveEnterTimestamp before the fix and left it unchanged after); First install step 3 now says a second run restarts nothing. Earlier: Written from the applied module (18 resources, no change to existing ones) and two provisioning runs on ge-dev-temporal: the first created both schemas and the ge-dev namespace, the second printed no changes; a tampered sha256 stopped the run with exit 3 before install; the IAP tunnel answered cluster health SERVING; ge-dev-temporal has no CONNECT on ge."
  status: pass
stale_after: "2027-03-25"
related:
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
covers:
  - "infra/temporal/**"
  - "infra/control-plane/modules/temporal-server/**"
  - "infra/control-plane/dev/temporal.tf"
---

# Hosted Temporal Server

## What runs where

`ge-dev-temporal` (`e2-small`, `us-east1-b`) runs `temporal-server` with all four
services in one process, `temporal-ui` on `:8080`, and the Cloud SQL Auth Proxy
on `127.0.0.1:5432` with `--auto-iam-authn`. History and visibility are the
`temporal` and `temporal_visibility` databases on `ge-dev-pg`, owned by the
`ge-dev-temporal@…iam` identity, which cannot connect to `ge`. The VM sits in its
own VPC. One ingress rule admits Google's IAP range on 22, 7233 and 8080, a second
admits the main VM's peered app subnet (`10.123.0.0/24`) on 7233 alone
(`allowed_client_cidrs`), and `tailnet.nft` lets the tailnet reach 7233 alone. The frontend requires a
client certificate signed by the CA in `ge-dev-temporal-tls-ca-*`; the UI and
the server's system worker present the server certificate, which is also a
client certificate. `numHistoryShards` is 512 and cannot change for the life of the cluster.

## First install

1. `mise run control-plane:tf:plan`, check that the plan adds only
   `module.temporal_server` resources, then apply with the confirm token.
2. As the migrator, once per database, run the grants (they also create the
   `btree_gin` extension, which only `cloudsqlsuperuser` may create):
   ```bash
   cloud-sql-proxy --port 55432 --auto-iam-authn \
     --impersonate-service-account "$(terraform -chdir=infra/control-plane/dev output -raw migrator_service_account)" \
     "$(terraform -chdir=infra/control-plane/dev output -raw instance_connection_name)" &
   for db in temporal temporal_visibility; do
     psql "host=127.0.0.1 port=55432 user=<migrator_database_user> dbname=$db sslmode=disable" \
       -v database_name=$db -v temporal_user=<temporal_database_user> \
       -f infra/temporal/grant_temporal.sql
   done
   ```
3. Make the CA and the server certificate once (a second run changes nothing):
   ```bash
   PROJECT=general-envs-poc-20260824 TLS_SECRET_PREFIX=ge-dev-temporal-tls infra/temporal/tls.sh init
   ```
4. `mise run temporal:provision`. It verifies every artifact against
   `release.toml`, installs the units, creates or upgrades both schemas with
   `temporal-sql-tool`, places the TLS files and the tailnet firewall, starts the
server and creates namespace `ge-dev` (30-day
   retention). A second run prints `no changes` and restarts nothing.

## Reaching it

Each process mints its own client certificate; the command prints the four
`GE_TEMPORAL__TLS_*` lines to add beside `GE_TEMPORAL__ENDPOINT=ge-temporal:7233`
and `GE_TEMPORAL__NAMESPACE=ge-dev`:

```bash
PROJECT=general-envs-poc-20260824 TLS_SECRET_PREFIX=ge-dev-temporal-tls \
  infra/temporal/tls.sh client worker ~/.config/ge/temporal
```

A deployed host reads its pair from Secret Manager instead. `tls.sh client-secret
<name>` adds one `ge-dev-temporal-tls-client-<name>` version holding certificate then key,
so the pair is always matched, and keeps the key
only in its mode-0700 temp dir; the main VM's `main-api` and `main-worker` pairs are
made this way ([main VM runbook](main-vm.md)).

The `temporal` CLI takes the same files as `--tls-ca-path`, `--tls-cert-path`,
`--tls-key-path` and `--tls-server-name ge-temporal`. Off the tailnet,
`mise run temporal:tunnel` puts the frontend on `localhost:17233`; the server
name keeps the certificate check working through the tunnel. The UI is reachable
only through IAP: `gcloud compute start-iap-tunnel ge-dev-temporal 8080
--local-host-port=localhost:18080 --zone us-east1-b`.

Every certificate the CA signed is trusted until the CA is replaced; there is no
revocation list. A leaked client key means re-running `tls.sh init` against
emptied `ge-dev-temporal-tls-*` secrets and minting every client again.

Since 2026-10-02 `tls.sh` writes subject and authority key identifiers itself:
OpenSSL 4 (Homebrew, 2026-09-29) stopped adding them, and Python 3.13's default
verification refuses a chain without them. A client minted on a Mac with OpenSSL 4
before that fails its handshake (`Missing Authority Key Identifier`); mint it again.

## Upgrade

Pin the new server, CLI or UI in `release.toml` (release at least 14 days old,
sha256 from its checksums file), then `mise run temporal:provision`: it runs
`update-schema` for both databases before restarting the server. Workflows
survive the restart; activities in flight retry after their heartbeat timeout.

## Operating jobs

- `temporal workflow describe -w job-<job_id>` shows a job's pending step.
- `temporal workflow cancel`, never `terminate`, a stuck job workflow: cancel
  lets the row's own cancel path run. If a workflow was terminated anyway, the
  `orphan-reconcile` Schedule clears the row's `workflow_run_id` within five
  minutes and the dispatcher starts a new one from the row.
- `temporal schedule list` shows the housekeeping Schedules; pausing one stops
  that sweep only.

## Loss recovery

If the Temporal databases are lost, re-run provisioning to recreate the schemas
and namespace, then clear `workflow_run_id` on every non-terminal `temporal` row.
The dispatcher starts a workflow per row and each enters at the phase its row is
in, because the row, not history, holds the job's state.
