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
timestamp: "2026-10-08T01:45:41Z"
status: stable
sources:
  - "infra/temporal/README.md"
  - "infra/temporal/dynamicconfig.yaml"
  - resource: "infra/control-plane/modules/temporal-server/main.tf"
verified:
  by: "claude/docs/temporal-outage-2026-10-07"
  at: "2026-10-08T01:45:41Z"
  method: "Outage record link (2026-10-07): attestation only; the related list gains okf/runbooks/temporal-host-outage-2026-10-07.md, checked to resolve; no body text changed or re-read. Earlier: Runner signer bytecode (2026-10-07): read the added sentences against infra/runner-builder/provision.sh (uv sync --compile-bytecode, compileall over services/*/src and packages/*/src, chmod a+rX) and ge-runner-image-builder.service (TimeoutStartSec=120); the 117-second import was measured on ge-dev-temporal with python -X importtime as the signer user; test_provision_precompiles_the_signers_read_only_sources and the sync test red then green. The rest of the note was not re-read. Earlier: Temporal memory (2026-10-07): read the new paragraph against infra/temporal/dynamicconfig.yaml, config.yaml (dynamicConfigClient), temporal-server.service and provision.sh; Temporal 1.31.2 (darwin build) started on SQLite with this file and logged all six keys and no conversion error; test_temporal_holds_little_in_memory red then green. The rest of the note was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): read against infra/temporal/tls.sh (umask 077, mktemp -d under ~/.cache/ge-ops, removed by its trap; the loop that clears a folder whose owner pid, kept in its name, is no longer running, and the find that clears any a day old). Earlier: Snapshot clone repair (2026-10-05): the actual Git 2.39 shared-clone and foreign-repository rejection regression fails on the previous installer and passes with exact active admin-directory trust on the existing VM. Read only the added clone paragraph against the two safe.directory registrations. The unchanged client handshake tests also fail with system LibreSSL SHA-1 leaves and pass after explicit SHA-256 signing and named curve encoding; read only the added certificate paragraph against tls.sh. No whole-note or trial verification is attested. Earlier: Existing-permission retry (2026-10-04): read the repair passages against the attended installer. The real-Git retry regression fails on e5f38e327; 16 installer checks pass locally with three Linux skips, and all 19 pass on the existing Linux VM after that regression fails on prior source. Outside private-file canary mode and bytes stay unchanged. No new live activation, build, trial or whole-note verification is attested. Earlier: Restrictive umask review (2026-10-04): read only the corrected activation-retention and deployment-permission passages against provision.sh and the unchanged real-Git repeat regression. Two new shell/Git permission regressions failed on published source and pass with explicit known_hosts mode/group plus non-secret checkout umask. 15 installer checks pass locally with three Linux skips; all 18 pass on the existing Linux VM after the two prior-source regressions fail there. This entry does not attest a new live activation, build, trial or whole-note verification. Earlier: Repeat install retention (2026-10-04): read the same-revision retention passage against the provisioner removal guard. The real-Git repeat-install regression fails on prior source; 13 installer checks pass locally with three Linux-only skips, and all 16 pass on Linux after its prior-source regression fails. Reinstalling the active revision preserves rollback checkouts; genuine upgrades still prune and uv cache cleanup still runs. This tests installer behavior only, not a new live activation, build, trial or whole-note verification. Earlier: Managed release retention (2026-10-04): read the changed installer retention passages against provision.sh. The real-Git retention regression fails on prior source; 12 installer checks pass locally, with three Linux-only checks skipped. On Linux, three new regressions fail on prior source and all 15 installer checks pass after the fix. Current and preceding registered managed revisions survive; protected paths remain untouched, cleanup failures warn, and readiness failure skips cleanup. This tests installer behavior only, not a signer restart, build, trial or whole-note verification. Earlier: Cache warning (2026-10-04): a fresh real-shell regression failed when cleanup returned 1 after healthy activation; nine installer checks pass locally, two Linux activation checks skipped; all eleven pass on Linux after the regression failed there. Failed cache pruning reports a warning while preserving activation success; failed readiness still fails and skips pruning. This tests the installer only; the running signer code is unchanged. Earlier: Existing-host feedback (2026-10-04): read only changed signer installation, trust-version and Temporal metadata-isolation passages against the attended provisioner, fetch_trust, units and nft policy. 244 focused checks passed locally; three Linux-only checks were skipped there. On Linux, seven metadata-isolation regressions failed on prior source and all eight checks passed after the fix, including real IPv4/IPv6 HTTP and DNS-over-TCP probes in a fresh network namespace. All nine attended installer checks passed on Linux; three prior-source installer regressions and separate interpreter/prune regressions failed before fixes. Automatic application updating was removed; image builds still fetch reviewed main on demand. Root, proxy and signer remain trusted metadata principals. This entry does not attest final runtime rollout, a new build/trial, reboot or whole-note verification. Earlier: Rejection-write failure (2026-10-04): the Linux /dev/full regression failed on b1e3c2fdb and passes after restoring the old link before a guarded marker write; all nine release/provision checks pass. Existing-host update b1e3c2fdb activated as 37512@ge-dev-temporal; Type=notify waited 41 seconds for Temporal startup, service restarts remain zero, and matching signer trust, metadata credential renewal, Cloud Build list access, private registry inspection and both fresh poller types passed again. No build, trial or whole-note verification is attested. Earlier: Review fixes (2026-10-04): read only signer update, readiness and trust-rotation passages against the current scripts, Type=notify unit and runner_main. 218 focused tests passed locally; four Linux release tests were skipped there. On existing Linux, three new regressions failed on prior scripts and all eight release/provision checks passed with fixed scripts. Actual rename-then-interruption trust regression failed before its fix; six trust checks pass. Unix readiness datagram and worker-context ordering checks pass. Reviewed-main installer authority is documented as a remaining TM-17/TM-24 risk, not sandboxing or formal risk acceptance. These checks launch no build or trial and do not attest new runtime activation or whole-note verification. Earlier: Production signer activation (2026-10-04): existing ge-dev-temporal serves both ge-runner-images poller types as 35777@ge-dev-temporal. Matching Secret Manager signer trust, VM metadata controller credential renewal, private registry inspection, Cloud Build list access and enabled signer/release timer passed live. Main API readiness and worker state/restart count passed. Three real-Git Linux release checks passed after failing on prior scripts; systemd rejected the old SSH assignment and accepted the corrected unit. Mac signer remains disabled. No new trial, reboot or whole-note verification is attested. Earlier: Existing-host signer (2026-10-04): read only the added placement and Mac-independence passages against runner_main, controller_credentials, fetch_trust and the systemd/provision/release assets. Optional controller impersonation regression failed on prior code; 210 focused controller, executor, admission, registry, trust-fetch and role checks passed; key rotation now removes replaced private files. This entry does not attest production startup, the release timer or the whole note. Earlier: Read step 4 against infra/temporal/provision.sh; test_tailscale_never_takes_over_the_vms_dns red then green. Earlier: tls.sh key identifiers (2026-10-02): new paragraph on the explicit subjectKeyIdentifier/authorityKeyIdentifier and the OpenSSL 4 cause; read against infra/temporal/tls.sh (leaf extensions and the CA's -addext); test_temporal_tls_script red under OpenSSL 4.0.3 before, green after."
  details: "Outage record link (2026-10-07): related list only, linking the 2026-10-07 outage record. Earlier: Runner signer bytecode (2026-10-07): the signer paragraph now names the 120-second start deadline and says the provisioner precompiles the signer's bytecode. Earlier: Temporal memory (2026-10-07): new paragraph on the cache limits in dynamicconfig.yaml, GOMEMLIMIT in the unit, and the 2026-10-07 outage they answer. Earlier: No OS temp folder in tooling (2026-10-05): the tls.sh paragraph says where the script works. Earlier: Temporal DNS (2026-10-03): provision step 4 says the tailnet join keeps resolv.conf on the metadata resolver, and an already-joined VM is corrected."
  status: pass
stale_after: "2027-03-25"
related:
  - "okf/runbooks/temporal-host-outage-2026-10-07.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/adrs/adr-0005-temporal-workflow-orchestration.md"
covers:
  - "infra/temporal/**"
  - "infra/runner-builder/**"
  - "infra/control-plane/modules/temporal-server/**"
  - "infra/control-plane/dev/temporal.tf"
---

# Hosted Temporal Server

## What runs where

`ge-dev-temporal` (`e2-standard-2`, `us-east1-b`) runs `temporal-server` with all four
services in one process, `temporal-ui` on `:8080`, and the Cloud SQL Auth Proxy
on `127.0.0.1:5432` with `--auto-iam-authn`. History and visibility are the
`temporal` and `temporal_visibility` databases on `ge-dev-pg`, owned by the
`ge-dev-temporal@…iam` identity, which cannot connect to `ge`. The VM sits in its
own VPC. One ingress rule admits Google's IAP range on 22, 7233 and 8080, a second
admits the main VM's peered app subnet (`10.123.0.0/24`) on 7233 alone
(`allowed_client_cidrs`), and `tailnet.nft` lets the tailnet reach 7233 alone.
`tailscaled`, `temporal-server` and `temporal-ui` require and start after
`tailnet-firewall.service`, so a failed firewall stops them. The frontend requires a
client certificate signed by the CA in `ge-dev-temporal-tls-ca-*`; the UI and
the server's system worker present the server certificate, which is also a
client certificate. `numHistoryShards` is 512 and cannot change for the life of the cluster.

Temporal keeps its memory bounded. `dynamicconfig.yaml` caps the history cache at 4096
workflows for 5 minutes with background eviction on, and keeps events in one 16 MB
host-level cache for 5 minutes; a miss re-reads the workflow from Postgres.
`GOMEMLIMIT=5GiB` in the unit makes Go collect and return memory before the 8 GB VM
fills; it is a heap target, never a restart. On 2026-10-07 the 1.31.2 defaults (128,000
workflows for an hour, 512 KB of events per shard) filled the then 2 GB VM until the frontend
stopped answering from 15:37 UTC, and every worker schedule, model listing included, stalled.
On 2026-10-29 that VM (an e2-small) ran past its CPU share with 652 workflows open against a
512-entry cache: from 19:15 UTC every job start timed out or got `shard status unknown`, and
no job left the pending state. It moved to `e2-standard-2` with the cache and heap target above.
Measured on that day's backlog of about 530 jobs: before, VM CPU 65-118% of its share (5-minute
means), load 4-6 and about 119,000 server errors in 40 minutes; after, CPU 23-27%, no server
errors and jobs starting again. Acceptance is no job-start timeouts with CPU under 50% on a
backlog that size.

The same existing VM hosts `ge-runner-image-builder.service` as a separate Unix
identity, with no Docker daemon. The signer uses VM metadata credentials to
impersonate the restricted controller, fetches its existing Secret Manager
halves at explicit numeric versions on each start and polls only `ge-runner-images`. Image builds run on
fresh managed Cloud Build workers. Contract changes fetch reviewed source without
updating the signer application. Rare application updates use the attended
provisioner. Both `prepare` and installation wait for an exclusive lock on
`/var/cache/ge-runner-release/provision.lock` before setting up keys. The installer
holds it through activation, rollback and cleanup. Provisioning does not depend
on a Mac, user OAuth session or new VM.
Macs are for local development and recovery files only. Follow the
[signer installation and recovery](../../infra/runner-builder/README.md) when
installing or updating its host files; Temporal server provisioning stays separate.
Systemd waits for the signer to enter its Temporal worker context before startup
succeeds, with a 120-second deadline. The provisioner precompiles the signer's bytecode,
since the signer cannot write it into its release; uncompiled, its imports took 117
seconds on 2026-10-07 and the builder looped on that deadline while runs waited. The signer imports none of the API's services: the Temporal helpers it shares with the API live in the leaf module `ge_api.temporal_client`. Importing `ge_api.services` pulled in litellm and held 336 MB of this 2 GB VM at idle (measured 2026-10-18); the signer now imports in 95 MB, and `test_runner_main_does_not_import_the_api` keeps it there. Its source archive streams each Git bundle and hashes in chunks (`ge_core.file_digest`), so a build no longer holds the 144 MB repository bundle in memory. Host-file updates explicitly restart it.
If switching the release link, installing the unit, reloading systemd, enabling it or starting it fails, or HUP, INT or TERM arrives,
the installer replays the prior checkout link, unit file, unit symlinks and running state it saved before its first change,
in `/var/cache/ge-runner-release` (`signer-rollback` and `signer-unit.previous`). It recreates the recorded symlinks under `/etc/systemd/system` and `/run/systemd/system` itself instead of running `systemctl enable`, and copies a masked unit (a link to `/dev/null`) or a dangling unit link back as the same link. A failed `is-active` query counts as running. With a prior checkout link, the replay restarts the signer only when the install moved that link or replaced the process (a different or unreadable `InvocationID`), so a run killed before its first live change leaves the signer serving. With no prior checkout link, the replay stops a running signer only when its systemd `InvocationID` differs from the recorded one, meaning the install already started the candidate, and leaves it when the ID matches or either ID could not be read.
A kill or a failed replay step other than the restart keeps the record, and the next run, `prepare` included, replays it right after taking the lock, before any setup.
A failed restart in the replay prints `runner signer rollback restart failed` and removes the record, so later runs go on to install; the operator repairs the signer. Successful activation of a different revision keeps
current and preceding managed checkouts and removes older registered revisions.
Reinstalling the active revision skips worktree removal, so older registered
checkouts remain. Both cases prune the uv cache; cleanup failure warns without
failing activation. The earlier release timer is
removed during setup. The installer repairs earlier restrictive permissions in the non-secret Git and managed Python deployment trees before preparing the environment; private keys are outside that repair.
The installer trusts the exact active checkout and its linked Git admin directory
for the signer. The latter is required for Git 2.39's shared snapshot clone;
unrelated repositories remain refused.
Cloud SQL proxy runs as `ge-cloud-sql-proxy`; Temporal and UI remain `temporal`.
The existing nft output hook rejects Temporal metadata TCP except DNS on port 53
for both IP families. Their units prohibit privilege gain. Root, proxy and signer
users remain inside the metadata/controller trust boundary.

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
   `init` runs take turns, from one machine or several, so no stored key and
   certificate come from two runs. A run first sets the `tls_init` annotation on
   `ge-dev-temporal-tls-ca-key`, sending the secret's etag it just read. Secret Manager
   refuses that write when the etag has changed, so of two runs that found the
   annotation unset, only one can set it. On exit, Ctrl-C included, it
   clears the annotation if it still holds its own value. A run that finds the
   annotation set writes nothing, exits 1 and names the holder (host, pid, UTC time);
   one that loses that write also writes nothing and exits 1. Run it again once the
   other run has ended. A run killed with
   `kill -9`, or on a machine that went away, leaves its value; run `init` again and
   clear it with the exact `--etag` command it prints, so a delayed clear fails after
   another run has taken the lock.
   `init` already lists, reads and adds versions; the lock also needs
   `secretmanager.secrets.get` and `secretmanager.secrets.update` on that secret.
   Secret Manager Admin holds all five permissions. Secret Version Manager with Secret
   Accessor holds neither of the two the lock adds. With that account gcloud prints the
   refusal, and the run exits 1 having written nothing.
4. `mise run temporal:provision`. It verifies every artifact against
   `release.toml`, installs the units, creates or upgrades both schemas with
   `temporal-sql-tool`, places the TLS files and the tailnet firewall, joins the
   tailnet with `--accept-dns=false` (and sets it on an already-joined VM, so
   `/etc/resolv.conf` stays on the metadata resolver, not MagicDNS), starts the
server and creates namespace `ge-dev` (30-day
   retention). A second run prints `no changes` and restarts nothing.
   Before enabling the proxy, the provisioner restarts `tailnet-firewall` if the unit
   is inactive or the hash of `tailnet.nft` and `tailnet-firewall.service` differs
   from the last successful restart. It writes `firewall.applied` in
   `/var/cache/temporal-provision/` after the restart succeeds.
   Once the frontend answers on 7233 the provisioner stores a hash of the Temporal
   files (the proxy, server, UI, CLI and SQL tool binaries, `instance.env`, the
   two server configs and the UI config, the three TLS files and the three units) in
   `/var/cache/temporal-provision/temporal.applied`. It restarts the proxy when the run
   counted a change, when that hash differs from the stored one, or when the proxy is
   inactive. It restarts the server and UI together when the run counted a change or
   the hash differs, so a run that stopped after placing a file is finished by the next.
   When neither holds, it runs `systemctl start`, which starts a stopped server or UI
   on its own and leaves a running one alone. In the tailnet step, after the last
   `tailscale` call, it restarts `tailscaled` when the hash of its two binaries and
   unit differs from the one in `tailscaled.applied`; that step runs once the tailnet
   key has a version. With no stored hashes the first run restarts the firewall,
   proxy, server and UI, and `tailscaled` once the key has a version.
   Its `place` helper creates missing parent directories with `mkdir -p` and copies
   with `install -m`, avoiding GNU-only `install -D`; Linux behavior is unchanged.

## Reaching it

Each process mints its own client certificate; the command prints the four
`GE_TEMPORAL__TLS_*` lines to add beside `GE_TEMPORAL__ENDPOINT=ge-temporal:7233`
and `GE_TEMPORAL__NAMESPACE=ge-dev`:

```bash
PROJECT=general-envs-poc-20260824 TLS_SECRET_PREFIX=ge-dev-temporal-tls \
  infra/temporal/tls.sh client worker ~/.config/ge/temporal
```

`tls.sh client` and `client-secret` refuse the name `ca` with exit 2, before any secret
is read, because the new pair would overwrite the CA certificate copy in `<dir>` or the
CA key in the work folder. The refusal ignores case and any directory part (`CA`,
`./ca`), since a Mac's filesystem reads `CA.pem` as `ca.pem`.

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

`tls.sh` works in a private folder under `~/.cache/ge-ops/`, removed on exit (a killed run's
folder is cleared by the next run: by the owner pid in its name, or once it is a day old), never the OS
temp folder. It explicitly uses SHA-256 signatures and named P-256 curve encoding.
The Mac's system LibreSSL defaults produce SHA-1 and explicit curve parameters,
which Python TLS refuses. These settings apply to newly minted files.

Since 2026-10-02 `tls.sh` writes subject and authority key identifiers itself:
OpenSSL 4 (Homebrew, 2026-09-29) stopped adding them, and Python 3.13's default
verification refuses a chain without them. A client minted on a Mac with OpenSSL 4
before that fails its handshake (`Missing Authority Key Identifier`); mint it again.

## Upgrade

On existing hosts the first provision with the expanded Temporal hash restarts the
proxy, server and UI once because the hash now includes `temporal` and
`temporal-sql-tool`. The firewall also restarts once to record its first hash.

Pin the new server, CLI or UI in `release.toml` (release at least 14 days old,
sha256 from its checksums file), then `mise run temporal:provision`: it runs
`update-schema` for both databases before restarting the server. Workflows
survive the restart; activities in flight retry after their heartbeat timeout.

For each database, the provisioner runs `setup-schema -v 0.0` and retries the
update once when the SQL tool reports that reading the current version failed
because the `schema_version` table does not exist. Other errors, including a
missing row in that table, stop provisioning with exit 5 and the original
diagnostic. A failed setup or retry also stops provisioning with exit 5.

## Operating jobs

- `temporal workflow describe -w job-<job_id>` shows a job's pending step.
- `temporal workflow cancel`, never `terminate`, a stuck job workflow: cancel
  lets the row's own cancel path run. If a workflow was terminated anyway, the
  folded `orphans` step (`reconcile_orphans`) of `remote-lane-reconcile` clears the row's `workflow_run_id` at the reconcile interval (300 s default)
  and the dispatcher starts a new one from the row.
- `temporal workflow describe -w reconcile.<deployment>` shows the deployment's one
  reconcile loop; terminating it stops every housekeeping sweep and the dispatcher's recovery
  wake until the next worker start signal-with-starts it again. A single sweep is turned off
  by its setting, since `schedules.housekeeping` is the registry the loop runs.
- An `analyze-rebuild-<kind>-<owner>` run whose workflow tasks still time out once the worker's
  load has settled cannot replay its history and never recovers. `TemporalReportedProblems` then
  shows `WorkflowTaskTimedOut` with no pending activity, while other runs complete their workflow
  tasks. Timeouts in the replay burst after a worker restart clear on their own
  ([worker loop runbook](worker-loop.md)). Terminate the stuck run with
  `temporal workflow terminate -w <workflow id> -r <run id>`, since cancel needs a workflow task.
  Board marks stay in Postgres, and the next ask starts a fresh run that opens with a pass
  (2026-11-16, #2007).

## Loss recovery

If the Temporal databases are lost, re-run provisioning to recreate the schemas
and namespace, then clear `workflow_run_id` on every non-terminal `temporal` row.
The dispatcher starts a workflow per row and each enters at the phase its row is
in, because the row, not history, holds the job's state.
