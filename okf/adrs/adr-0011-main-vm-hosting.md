---
type: adr
title: "ADR-0011: Production on One Main VM, Released Through a Bucket"
description: "Production leaves the laptop for one e2-standard-2 VM behind a Cloudflare tunnel, on hosted Temporal and the KMS vault; every merge builds its images, and a published release migrates and ships through a bucket whose writes wake the VM (ADR-0028)."
resource: "infra/control-plane/dev/main_vm.tf"
tags:
  - adr
  - hosting
  - gcp
  - release
  - security
timestamp: "2026-10-12T02:10:00Z"
status: stable
sources:
  - "infra/control-plane/dev/main_vm.tf"
  - "infra/control-plane/dev/deployer.tf"
  - "infra/control-plane/dev/release_events.tf"
  - "infra/control-plane/dev/network_app.tf"
  - "infra/control-plane/dev/vault.tf"
  - "infra/main-vm/compose.yaml"
  - "infra/main-vm/startup.sh"
  - "infra/main-vm/ge-release.sh"
  - "infra/main-vm/set-release.sh"
  - "scripts/release_report_wait.py"
  - ".github/workflows/build-images.yml"
  - ".github/workflows/migrate-database.yml"
  - ".github/workflows/deploy.yml"
  - ".github/workflows/release.yml"
verified:
  by: "claude/deploy-plugin-job"
  at: "2026-10-12T11:30:00Z"
  details: "Deployer reads VM metadata (2026-10-12): the deployer's rights now include reading the VM's metadata. Earlier: Plugin-run image (2026-10-11): decisions 6 and 7 name the third release image and the deployer's right to set the plugin job's image. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; set-release.sh's two temp files moved to ~/.cache/ge-ops, which no decision here depends on. Earlier: EC2 lane retired (2026-10-05): decision 1's amendment no longer says the EC2 security group admits the egress address, and the registry-puller consequence says the account left with the lane. Earlier: Restacked on main after #615/#616 (2026-10-02): both sides kept; AWS Batch retired (2026-10-02): the AWS key consequence is replaced by the keyless puller grant that stays."
  method: "Read the sentence against deployer.tf's custom role. The rest of the ADR was not re-read. Earlier: Read decisions 6 and 7 against build-images.yml, deploy.yml and infra/control-plane/dev/plugin_run.tf. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for set-release, tmp and release.json: decision 7 describes the release object the deploy writes, which is unchanged. Earlier: EC2 lane retired (2026-10-05): read against infra/control-plane/dev/main_vm.tf (main_vm_egress comment; no main_vm_mints_registry_pulls binding) and tests/main_vm.tftest.hcl (12 terraform tests pass). Earlier: AWS Batch retired (2026-10-02): read against main_vm.tf (main_vm_awsbatch secret and reader removed, main_vm_mints_registry_pulls kept), startup.sh and compose.yaml (no /etc/ge/aws); control-plane terraform test 16 passed. Earlier: Main VM static egress (2026-10-02, U8): read against main_vm.tf (google_compute_address.main_vm_egress, access_config nat_ip on the VM), network_app.tf (router and NAT removed; iap-ssh the only ingress rule), outputs.tf main_vm_egress_ip; control-plane terraform test 16 passed; a read-only plan against live state shows 1 add, 1 in-place update (access_config only), 2 destroys (router, NAT). Earlier: No Cloud SQL proxy (2026-09-30, parity lane D): decision 1 no longer lists the Cloud SQL proxy; each container opens Cloud SQL in-process (PR 583's connector), read against compose.yaml and startup.sh. Earlier: AWS key on the VM (2026-09-30, parity lane D): a consequence now says the ge-awsbatch-worker key is a Secret Manager version startup.sh writes 0400 and compose mounts read-only into api and worker, and that the runtime account mints ge-registry-puller tokens; read against main_vm.tf (main_vm_awsbatch, main_vm_mints_registry_pulls), startup.sh and compose.yaml. Decisions 1-7 are unchanged. Earlier: Coming-soon page (2026-09-29): decision 2 now says the apex is the landing/ Worker (ge-coming-soon) on its custom domain, not a tunnel route; read against landing/wrangler.jsonc and the live DNS. Earlier: Cutover follow-up (2026-09-29): decision 2 drops the Cloudflare Access app, which the owner removed; WorkOS invite-only sign-in is the one gate, with allowSignUp false read back from the Staging AuthKit settings; checked live: dev.general-environments.ai answers 307 to /benchmarks with no Access redirect. Earlier: Cutover (2026-09-29): decision 2 now names dev.general-environments.ai behind Cloudflare Access as the tunnel's route, read against the live tunnel configuration (one hostname route plus 404). Earlier: Opus review (2026-09-29): a later nightly batch needs Migrate's pending condition and the migrator trust policy to admit the schedule event, not only a schedule line; read against migrate-database.yml and github_migrations.tf. Earlier: Deploy every merge (2026-09-29): decision 6 amended in place by the owner: every merge builds, migrates and releases; the nightly window moves to the alternatives as tried and dropped; release-window.yml leaves the sources; the consequences name the merge's actor and an approval refused by a later merge. Read against build-images.yml, migrate-database.yml and deploy.yml. Earlier: PR 527 third round (2026-09-29): the consequence now says any release, not only a rollback, is refused across a different Alembic head or while a failed newest migration run leaves the head unknown; read against deploy.yml and last-release.sh. Earlier: Main VM layer 3 (2026-09-28): read against main_vm.tf, deployer.tf (release bucket, getGuestAttributes only), network_app.tf, vault.tf, infra/main-vm/*, and build-images.yml, release-window.yml, migrate-database.yml and deploy.yml; terraform test 4 runs and the watcher, set-release and workflow suites green; tunnel ge-main answered 530 (no connector yet) and the three redirect names answered 301 on 2026-09-28."
  status: pass
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/runbooks/main-vm.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/temporal-server.md"
depends_on:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
---

# ADR-0011: Production on One Main VM, Released Through a Bucket

## Status

Accepted. Supersedes decision 4 of [ADR-0010](adr-0010-invite-only-hosted-dev.md).
Decision 6 is superseded by [ADR-0028](adr-0028-deploys-ship-on-a-release.md): a merge
builds its images, and a published GitHub release migrates and deploys.

## Date

2026-09-28; decision 6 amended 2026-09-29 and superseded 2026-12-10.

## Context

Production ran on the owner's laptop: API, web, worker, orchestrator, the file
credential vault and the run data. PR 503 moved job execution onto a hosted Temporal
server, and ADR-0010 planned one e2-medium VM for invited friends with its own Temporal
dev server and Caddy. The owner wants the laptop to stop being production, friends and
the owner on one site. On 2026-09-29 the owner chose releasing every merge over the
nightly window this ADR first set.

## Decision

1. **One VM is production and the friends' site.** `ge-dev-main` is an e2-standard-2
   running the API, web, worker and identity sync under compose (amended 2026-11-07: the
   services are api, web, worker, score-worker and finish-worker, and the WorkOS identity
   sync is a reconcile row in the worker); the API and each worker open Cloud SQL
   in-process with IAM login (amended 2026-09-30: the proxy sidecar is gone).
   It egresses from one reserved external address and SSH is IAP with OS Login
   (amended 2026-10-02: the Cloud NAT is gone and the fixed address is the VM's only
   way out; the VPC firewall still admits nothing but IAP SSH. The EC2 lane whose
   security group admitted that /32 was retired on 2026-10-05).
2. **A Cloudflare named tunnel is the edge.** The remotely managed tunnel `ge-main`
   routes `dev.standardenvs.com` (`dev.general-environments.ai` until the 2026-11-04 rename,
   #1451) to the web on `127.0.0.1:3000`. WorkOS invite-only
   sign-in is the one gate (owner, 2026-09-29: no Cloudflare Access screen in front).
   How sign-up is limited is documented with the build that signs people in since
   2026-12-24 (STA-1062).
   The main domain, `standardenvs.com`, is the public site in `landing/` (the landing page
   with its early-access form, About, blog and contact), a Cloudflare Worker serving
   static assets on its custom domain, off the VM entirely; the old names, `genenvs.ai`
   among them, each with its `www` name, redirect to it with a 301 (the
   [main VM runbook](../runbooks/main-vm.md) lists them). No port is open.
   The runbook also lists the tunnel's other routes and the redirect from the old
   `dev.general-environments.ai` name.
3. **The API and workers use the hosted Temporal server over VPC peering.** The API
   presents the `main-api` client certificate and the three workers share
   `main-worker`; each is one Secret Manager version holding certificate then key, so
   a half-finished rotation never pairs mismatched halves.
4. **Credentials are in the KMS vault**, a bucket with no object versions or soft
   delete, so a revoked secret leaves no copy.
5. **The dataset orchestrator runs natively on beast**, which builds images, from a
   worktree pinned to the released commit.
6. **Every merge builds, migrates and releases** (superseded by ADR-0028 on 2026-12-10:
   a merge builds only, and a published release starts Migrate, then Deploy). Build images makes the release images
   (control-plane and web, plus plugin-run since 2026-10-11) and an immutable
   egress sidecar tagged by commit. Since 2026-12-19 (STA-1059), Build images and
   Deploy build `runtime` first, as the base of control-plane and plugin-run;
   `runtime` is not in the release payload. It triggers Migrate database, which triggers
   Deploy. Deploy reuses the merge's images by digest and releases the commit
   Migrate decided on, so production's code and schema change with the same merge;
   its payload names the sidecar digest, and the VM's API/worker read it. Dispatching
   Migrate from the Mac makes the same decision by hand.
7. **The VM reads its release when the bucket announces it.** Deploy writes `release.json`
   (commit, digests, Alembic head) to a private bucket with a generation precondition.
   Since 2026-12-17 (STA-1058) the bucket's notification announces each write on the
   `ge-dev-release-changes` topic (`release_events.tf`). Each VM holds a Pub/Sub pull on its
   own subscription, filtered to its object, and reads the object at start and once per write
   with its own read-only identity. Every `curl` both agents and both set scripts make, the set
   scripts' storage writes included, has a one-shot deadline (their `gcloud` calls have none); a held pull's is 120 s, meant to outlast Pub/Sub's hold, which is unmeasured, and a pull it
   ends counts as an empty answer and is asked again at once (2026-12-21). A pass runs again after
   30 s unless it reached a finished outcome, and a failed pull waits the same 30 s. The main VM keeps the generation of its last
   healthy apply with the `release.conf` and `compose.yaml` it ran with, so a restart with both
   unchanged resumes from it instead of applying the running release again. `startup.sh` drops
   that record, so a boot still applies it. The VM's containers share its account, so one can take
   a wake from the subscription. Since 2026-12-18 `set-release.sh` and `set-zero-release.sh`,
   which Deploy and hand releases both run, therefore stop the agent over IAP SSH as the caller's
   own login (beast's in Deploy, since the deployer has no SSH) once its pass under way ends,
   write, and restart it, so its start pass reads the object itself. Each wait on that lock takes up
   to the script's report deadline on its own, as the report wait after it does, so a run can take
   several times that deadline (2026-12-19): a pass still holding it leaves the agent running, and
   the script writes and waits without restarting it. A restart that fails is tried
   once more as the script exits, and Zero's is queued (`--no-block`), since its agent starts after
   `ge-zero.service`, whose start takes the same swap lock. A taken wake can hold back a
   release only where the agent was not stopped, after an SSH call that failed or a lock wait that
   reached the deadline, where the script warns and goes on rather than failing the release
   (CLAUDE.md Code 14); a write made outside the two scripts also rests on the wake.
   Each VM publishes its outcome, the main VM naming the generation it applied and Zero the attempt
   it ran, to its own topic
   (`ge-dev-<vm>-release-reports`), which only that VM's account may publish to, so neither VM can
   send the other's report (2026-12-21). A report Pub/Sub refused goes again on the
   next pass, and the main VM keeps it in `release.owed` until then, beside any report kept before it
   (2026-12-22, each send publishes all of them), or publishes it once without keeping it when it
   cannot write that file. Deploy reads that VM's reports on its own
   subscription (`ge-dev-<vm>-release-reports`). Waiters sharing one subscription ack the reports
   each skips, and the operator has no grant on it, so a hand release writes, restarts the agent and
   waits on no report (2026-12-21). Deploy waits with `scripts/release_report_wait.py` until one
   deadline: 900 s for the main VM, where 600 s ran out on Deploys 49952728899 and
   50040086441 (2026-12-17), and 600 s for Zero; a stream that ends by itself, as on a refused
   grant, fails the wait at once with its error (2026-12-18). Before that the
   VM polled every 30 s and reported in guest attributes. The deployer can write that bucket,
   read the VM's metadata and its reports, and since 2026-10-12 set the
   in-app plugin job's image, acting as the plugin-run account (`plugin_run.tf`, #827),
   so the image it sets runs any code as `ge-dev-plugin-run` with that account's
   grants, as it already does for the VM's runtime account; it reads the `ge` image
   repository to do so (#854). Since 2026-10-26 it reads the Zero VM's metadata and report, and
   Deploy writes `zero.json` beside `release.json`; the Zero VM is woken and reports the same way. Since 2026-10-30 it also sets the
   `ge-billing` job's image, acting as the runtime account (`billing_job.tf`), and since
   2026-11-22 it mints the alert-triage resolver's token (`alert_triage.tf`). It holds
   nothing else. The swapped `api` container (`uvicorn` via `ge_api.serve`, left unchanged by
   `reuse-port.cjs` because it already drains and exits on `SIGTERM`) carries the workers'
   `stop_grace_period` of 150 s for open requests. Web keeps Docker's 10 s default:
   `images/web/reuse-port.cjs` attaches `SIGTERM`/`SIGINT` drain handlers once per HTTP server at
   `listen` time (destroying idle, 0-byte, partial-header, and upgraded sockets immediately and
   closing keep-alive sockets once all active or pipelined responses end, without mutating response
   headers or adding a timer or cap) instead of letting `server.close()` wait on preconnected,
   upgraded, or keep-alive sockets. Earlier web containers were
   force-killed at 2026-12-17 01:53:22 UTC (`ge-web-1722`) and 05:36:49 UTC (`ge-web-1724`),
   while interim `ge-web-1723` stopped in 0.11 s at 05:34:22 UTC; the exact production cause
   remains unconfirmed because no live socket state was recorded, so whether held sockets
   caused those kills and why `ge-web-1723` exited in 0.11 s stay open outside local
   reproduction. At shutdown (`SIGTERM`/`SIGINT`) it logs `ge-web sigterm idle=<n> active=<n>
   upgraded=<n> handles=<Type:n>` (appending `active_oldest_ms=<n> active_path=<path>` with query
   strings stripped and non-static identifier/token path segments normalized to `:id` when an
   active response is tracked) and `ge-web sigterm closed ms=<n>` on server close.
   As a trade-off, destroying partial-header sockets drops a request mid-send
   if its headers have not finished when `SIGTERM` arrives.

## Alternatives considered

- **API and web on Cloud Run, worker on a VM.** Rejected for now: two deploy paths and
  a public API surface, for traffic one VM serves.
- **Two VMs (friends and production).** Rejected: the same code and database twice.
- **Tailscale on the VM to reach Temporal.** Rejected: peering needs no auth key on the
  VM and keeps Temporal's frontend on private addresses.
- **A nightly release window.** Built in PR 527 because beast lagged, then dropped by
  the owner on 2026-09-29: every merge deploys (until ADR-0028 batched them by
  release on 2026-12-10, and by a four-hourly tick on 2026-12-11). Batching later needs more than a
  `schedule:` line: Migrate's `pending` condition and the migrator's GCP trust policy
  admit only `workflow_dispatch` and `workflow_run`, so both must accept the schedule,
  as ADR-0028 decision 8 does.
- **Releases through instance metadata.** Rejected in PR 525's review: `setMetadata`
  cannot be limited to one key, so a deploy token could rewrite `startup-script`,
  which runs as root at boot.

## Consequences

- The laptop runs no worker or orchestrator against production; local development
  uses its own deployment name or database and the local Temporal dev server.
- A migration reaches production with the code that needs it, in the release that
  carries both (ADR-0028), with no approval step: the migration environment has a
  `main` branch policy and no reviewer (GitHub API, 2026-12-24). A merge that adds a migration while that release runs makes it
  refuse, and a later release of a commit carrying that migration ships it. A rollback reuses an earlier release's recorded digests. Any release is
  refused across a different Alembic head, or while the newest migration run's outcome
  leaves the head unknown.
- The chain runs only for merges pushed and releases published by the owner, since the
  triggering actor carries through each workflow_run and Migrate database admits only
  the owner's actor id.
- A release starts when its set script restarts the VM's agent after the write, or, after a
  failed SSH call, a lock wait that reached the deadline, or for a write made outside the scripts,
  once Pub/Sub delivers the write's notification; overlapping releases are refused rather than one replacing the other.
- The VM has no docker worker, so gates and image builds stay on local stacks and beast.
- The runtime account holds no credential for a VM outside GCP. The AWS Batch key it once
  mounted (`ge-main-awsbatch-credentials`) left with that lane on 2026-10-02, and the
  `ge-registry-puller` account it could mint tokens for left with the EC2 lane on
  2026-10-05.
