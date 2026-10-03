---
type: runbook
title: "Runbook: Main VM"
description: "Mint the VM's Temporal certificates, fill its secrets, apply it, release through its bucket, and cut production over from the laptop."
resource: "infra/control-plane/dev/main_vm.tf"
status: draft
timestamp: "2026-10-03T02:05:00Z"
tags: [hosting, operations, gcp, temporal, cloudflare]
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-03T02:05:00Z"
  details: "Restacked on main after #618/#619 (2026-10-02): both sides kept; EC2 lane layer 2 (2026-10-02): read against env.example, deployment_switches.py (prod_value [gcpbatch,ec2]), images/control-plane/Dockerfile (openssh-client) and run_group_lanes._ec2_reasons. Earlier: Review fixes, layer 3 (2026-10-02): the scratch-disk paragraph no longer says the trial-artifact cache writes to /mnt/ge-data; SN-U7 serves artifacts from stored manifests with no cache. Read against trial_artifacts.py and settings.py (no trial_artifact_cache_* setting). Restacked on main after #643 and store-nothing #647-#651 (2026-10-02): both sides kept; Restacked on main after #615/#616 (2026-10-02): both sides kept; EC2 lane layer 2 (2026-10-02): the env-update snippet sets ALLOWED_LANES [gcpbatch, ec2], and a new item covers the EC2 lane's GE_EC2__ names, openssh-client and its readiness. Earlier: Earlier: AWS Batch retired (2026-10-02): read against compose.yaml (api and worker take *temporal, no /etc/ge/aws mount), startup.sh (no ge-main-awsbatch-credentials block), env.example (GE_RUNNER__ALLOWED_LANES=[\"gcpbatch\"], no GE_AWSBATCH), main_vm.tf (secret and reader removed; main_vm_mints_registry_pulls kept), deployment_switches.py (no awsbatch row); test_main_vm_compose, test_env_local_example, test_deployment_switches green; control-plane terraform test 16 passed. Main VM static egress (2026-10-02, U8): read against main_vm.tf (google_compute_address.main_vm_egress, access_config nat_ip on the VM), network_app.tf (router and NAT removed; iap-ssh the only ingress rule), outputs.tf main_vm_egress_ip; control-plane terraform test 16 passed; a read-only plan against live state shows 1 add, 1 in-place update (access_config only), 2 destroys (router, NAT). Attestation only (tls.sh key identifiers, 2026-10-02): tls.sh's commands and client-secret behaviour this note cites are unchanged; only the certificates' extensions gained key identifiers (temporal-server.md says why). Earlier: No Cloud SQL proxy (2026-09-30, parity lane D): the opening paragraph now says each container opens Cloud SQL in-process with IAM login from deploy.env's instance, with no proxy or socket; read against compose.yaml (x-database), startup.sh and the control-plane Dockerfile. Earlier: Parity switches (2026-09-30): the What-runs-where row, the AWS key and switch steps in section 2, the switch-registry section and the capability acceptance line, read against deployment_switches.py, capabilities.py, routers/health.py, startup.sh, compose.yaml, env.example and main_vm.tf; test_deployment_switches, test_main_vm_compose and main_vm tftest pass. Earlier: Taxonomy fallback line (2026-09-30): the beast orchestrator paragraph now names GE_API_TAXONOMY_FALLBACK_TRANSPORT=subscription from infra/beast/env.example and the unit's PATH; read against settings.py, subscription_taxonomy.py and infra/beast/ge-dataset-orchestrator.service. Earlier: Sign-in required (2026-09-30): the first acceptance line rewritten against (app)/layout.tsx and api/ge/[...path]/route.ts. Earlier: No local task data (2026-09-29): scratch disk section; the API writes no task bundles, the worker's local bundle cache is capped; re-read against sandbox.py, regrade.py, authoring.py and worker service.py _bound_bundle_cache. Earlier: Prod log stream (2026-09-29): section 6 names mise run main-vm:logs and main-vm:logs:prune (scripts/prod_logs.py), which read gcloud logging read by receive time, filtered by instance name and zone: each pass is one read with no page limit covering a 2-minute overlap (deduplicated by insert id) and at most 5 minutes forward to 10 s behind now, so a burst sharing one receive time is read in one call; it drains a backlog before sleeping (--once likewise catches up, and exits non-zero on a failed read while the endless stream retries), keeps its cursor in logs/.prod-logs-<project>-<zone>-<instance>.json so a restart resumes from it however long it was stopped, stops on an unreadable cursor instead of restarting, saves the logs' sizes before each append so a load after a killed or failed append truncates the partial batch and re-reads it, sets an event-time floor one 30-day retention back so gcloud's default one-day --freshness never applies, never reads before a first run's --since floor, holds a lock so a second stream on the same cursor is refused, defers SIGINT/SIGTERM while a batch's lines and cursor are written, prints gcloud's stderr on a failed read, and takes project, instance and zone from the same Terraform root (the live beta logging tail gave nothing in 30 s); run once against ge-dev-main it wrote logs/prod-api and prod-worker files; test_prod_logs_script green, with the review's full-page skip, trimmed-fraction ordering and gcloud-failure cases replayed red against the first version, Codex's restart, late-entry, tied-instant, stderr and backlog cases replayed red against the second, its long-outage, pre-floor, project-scope and concurrent-stream cases red against the third, its zone, failed-once, unreadable-cursor and burst cases red against the fifth, and its freshness, crash-mid-append and bad---since cases red against the sixth. Earlier: Coming-soon page (2026-09-29): the main domain is the landing/ Worker ge-coming-soon on its custom domain, deployed by .github/workflows/deploy-landing.yml on owner merges touching landing/** (stepping aside when main already holds a newer landing/ tree) with Node from .nvmrc, pnpm 10.32.1 and the lockfile's wrangler 4.131.2, and the landing environment's CLOUDFLARE_API_TOKEN; Dependabot watches /landing; the hand deploy uses the frozen install; covers gains landing/**; read against the workflow, landing/wrangler.jsonc and a local wrangler deploy --dry-run (5 assets read); test_deploy_landing_workflow green. Earlier: Harness ledger (2026-09-29): production showed every gateway-only harness unavailable because the control-plane image had no okf/research/gateway-smokes.json (checked in the running ge-api-1 container: /app/okf absent, /data/registry has no smoke ledger); the builder now stages it at /app/okf/research and deploy_decide.py counts it as deployable; test_the_image_ships_the_gateway_smoke_ledger_where_settings_find_it and test_every_file_an_image_archives_is_deployable red then green. Earlier: Cutover step 5 (2026-09-29): run for real; the first Deploy found the production environment variables unset (section 4 step 2), then beast's step failed with no user bus (Failed to connect to user scope bus), so release.sh now sets XDG_RUNTIME_DIR (test_a_runner_without_a_session_still_reaches_the_user_bus red then green; checked on beast with the variable unset); beast's production orchestrator was installed per this section and polls ge-dataset-publish; the Access app is gone and WorkOS sign-up is off. Earlier: Cutover (2026-09-29): steps 1-4 run for real: 33 resources applied, the runtime account needed serviceusage.serviceUsageConsumer (the storage adapter's quota project; the first release failed on it, the next was healthy), the tunnel's only route is dev.general-environments.ai behind a Cloudflare Access app, and the gateway credentials file stays on the laptop (the runtime account is a committed but not yet applied LiteLLM management invoker, checked against live IAM); main_vm tftest 9 passed. Earlier: #532 fifth round (2026-09-29): the merge-order skip also compares with the newest attempted release (last-release.sh newest-sha); test_a_failed_newer_release_still_supersedes_an_older_merge and test_newest_sha_is_the_latest_release_attempts_even_when_it_failed red then green. Earlier: #532 fourth round (2026-09-29): while paused, a late automatic release with the last release's Alembic head is skipped so it cannot undo a rollback; test_a_paused_late_code_only_release_never_undoes_a_rollback red then green. Earlier: #532 third round (2026-09-29): the commit rides Build's and Migrate's run names (CI's head_sha), and apply skips an automatic release the last release already contains; test_a_merge_migrates_and_deploys_the_commit_ci_built, test_migrate_takes_the_commit_from_builds_title and test_an_older_merge_never_rolls_back_a_newer_release red then green. Earlier: #532 second round (2026-09-29): a chain migrates and releases its Build's commit (workflow_run.head_sha), passed to Deploy in Migrate's run name, not main's tip; the mid-rollout migration trade-off is recorded; test_a_merge_migrates_and_deploys_the_commit_its_build_ran_for red then green. Earlier: #532 review (2026-09-29): Migrate and Deploy queue separately, on the jobs that act; read against migrate-database.yml and deploy.yml; test_a_deploy_never_cancels_a_waiting_migration red then green. Earlier: Opus review (2026-09-29): the chain CI, Build images, Migrate, Deploy uses all three workflow_run levels GitHub allows (GitHub Actions events docs), recorded under the workflow table. Earlier: Deploy every merge (2026-09-29): the release window is gone; the table lists Build images, Migrate database (after Build images, or dispatched, deciding like a merge and migrating when the newest run failed) and Deploy; a new list says what happens when main moves mid-chain (superseded queued runs, a chain releasing Migrate's later commit, an approval refused by a later merge); cutover step 6 dispatches migrate-database.yml; covers gains the deleted release-window.yml, so its removal is governed here. Read against build-images.yml, migrate-database.yml, deploy.yml, last-release.sh, github_migrations.tf and deployer.tf, and Actions runs 36501850861 (pending ran, migrate skipped: success) and 36340766578 (all skipped: skipped); test_database_migration_workflow and test_deploy_workflow_script red then green. Earlier: PR 527 third round (2026-09-29): every release, not only a rollback, is judged against the database head, and last-release.sh schema refuses when the newest migration run did not succeed (it may have committed before failing); --reuse stops on a registry error other than not found; root pyproject.toml and .python-version are deployable; release.sh links a missing worktree .env and keeps a written one; test_deploy_workflow_script, test_release_helpers_script and test_build_hosted_image_script red then green. A Migrate dispatched while paused does not deploy (the pause holds), and Deploy releases Migrate's own head_sha, which equals its github.sha; both answered with notes at the code. Earlier: PR 527 second round (2026-09-28): Deploy follows a window Migrate admitted (its pending job ran, per the jobs API read from run 36500855710) whatever the pause says later, and a failed newest attempt forces the next release (last-release.sh newest-state, deploy_decide pending --retry); test_deploy_workflow_script and test_release_helpers_script red then green. Earlier: PR 527 review (2026-09-28): beast's override is environment prod with OIDC identity (test_the_override_is_a_deployed_environment_the_settings_accept red then green), and release.sh fails when the orchestrator restarts within 30 s of its restart. Earlier: Layer 3 review (2026-09-28): only deploy.yml's Deployments (task main-vm-release) count as releases, a rollback is judged against the newest successful migration's head and runs while paused, and Migrate decides on the commit it migrates; test_release_helpers_script and test_deploy_workflow_script red then green. Earlier: Main VM layer 3 (2026-09-28): builds on merge and a nightly release window replace deploy-on-merge; migrations follow the window, not a merge; Deploy reuses the merge-built images by sha-<commit> tag; the Cloudflare tunnel ge-main and its redirects are recorded as created. Read against .github/workflows/{build-images,release-window,migrate-database,deploy}.yml and scripts/build_hosted_image.py --reuse; test_deploy_workflow_script and test_build_hosted_image_script red then green. Earlier: PR 525 Codex round (2026-09-28): beast's user unit needs lingering (read Linger=no on beast), so the install steps enable it; a failed tunnel-token read leaves the running tunnel alone. Earlier: Layer 3 review of PR 525's watcher (2026-09-28): a release is healthy only if no container restarts within 30 s of the health checks, each image key must name its own repository (control-plane, web), and unused images are pruned after a healthy report; test_ge_release_watcher_script red then green. Earlier: PR 525 review, web isolation (2026-09-28): web runs as uid 1000 with cap_drop ALL and no-new-privileges, and ge-web-egress.service loads a table rejecting that uid's TCP to 169.254.169.254 except port 53; the ruleset was loaded and exercised in a privileged container (uid 1000 reset in 2 ms on port 80, root untouched, port 53 passed the rule); test_main_vm_compose red then green. Earlier: PR 525 review, release pointer (2026-09-28): releases moved from the ge-release metadata key to gs://<project>-main-vm-release/release.json, which ge-release.sh polls every 30 s and set-release.sh writes with ifGenerationMatch; the deployer lost setMetadata, zoneOperations.get and actAs on the runtime account, and reports carry ge/release-generation instead of a cksum, so the retry key and none:<time> are gone. The GCS JSON API was probed live (404 missing, x-goog-generation, 304 on ifGenerationNotMatch, 412 on a stale ifGenerationMatch, a new generation per write); test_ge_release_watcher_script, test_set_release_script and the Terraform tests red then green. Earlier: startup.sh installs Docker at pinned versions; deploy.env.previous is kept only for an identical retry (commit and digests), test_main_vm_compose and test_ge_release_watcher_script red then green. The rollback now stops the VM, then retags prod rows to local before the vault moves back (retag-deployment refuses in-flight rows); each client pair is one secret, <prefix>-client-<name>, split on the VM. Earlier: Layer 2 second review (2026-09-28): a release is healthy only when /health/ready and the web say status ok and every compose service runs; a same-commit retry keeps deploy.env.previous; a failed stop retries as none:<time>; test_ge_release_watcher_script and test_set_release_script red then green, plus loop and failure-branch coverage. Earlier: Layer 2 review fixes (2026-09-28): a release reads only ge-release from metadata and takes its registry, Cloud SQL instance, Temporal endpoint and compose file from what startup.sh wrote at boot; the deployer gains compute.zoneOperations.get so gcloud can wait on setMetadata; an identical failed release is retried with a retry key. test_ge_release_watcher_script, test_set_release_script and the Terraform tests red then green. Earlier: Main VM layer 2 (2026-09-28): read against infra/main-vm/{compose.yaml,startup.sh,ge-release.sh,set-release.sh,env.example}, infra/temporal/tls.sh client-secret, main_vm.tf, deployer.tf, network_app.tf and mise.toml main-vm:release; test_ge_release_watcher_script, test_set_release_script, test_temporal_tls_script and the Terraform tests (5 runs) green. The metadata server's wait_for_change contract was probed live on ge-dev-temporal: an unset key answers 404, an unchanged etag returns 200 with the same ETag after timeout_sec, and a request without Metadata-Flavor gets 403. Earlier: Main VM layer 1 (2026-09-28): the control-plane image stages its runner-code wheels at /opt/ge/runner-code. Earlier: Written as the hosted dev VM runbook against scripts/build_hosted_image.py, images/*/Dockerfile and infra/hosted-vm/*. Acceptance: a signed-out visitor sees only the sign-in page and /api/ge/datasets answers 401."
  method: "CLI model listing (2026-10-02): the env rewrite sets GE_CLI_MODEL_LISTING_ENABLED and the image paragraph says the sweep lists with the baked CLIs; read against infra/main-vm/env.example, deployment_switches.py (PROD_ONLY, prod_value true) and cli_model_listing.baked_binary; test_deployment_switches and test_cli_model_listing green."
  status: pass
sources:
  - resource: "scripts/build_hosted_image.py"
  - resource: ".github/workflows/deploy-landing.yml"
  - resource: "scripts/prod_logs.py"
  - resource: "images/control-plane/Dockerfile"
  - resource: "images/web/Dockerfile"
  - resource: "infra/main-vm/compose.yaml"
  - resource: "infra/main-vm/env.example"
  - resource: "infra/main-vm/startup.sh"
  - resource: "infra/main-vm/ge-release.sh"
  - resource: "infra/main-vm/set-release.sh"
  - resource: "infra/beast/ge-dataset-orchestrator.service"
  - resource: "infra/beast/env.example"
  - resource: "infra/temporal/tls.sh"
  - resource: "infra/control-plane/dev/main_vm.tf"
  - resource: "infra/control-plane/dev/deployer.tf"
  - resource: "infra/control-plane/dev/network_app.tf"
  - resource: "infra/control-plane/dev/tests/main_vm.tftest.hcl"
  - resource: "services/api/src/ge_api/routers/people.py"
  - resource: "packages/ge-core/src/ge_core/deployment_switches.py"
  - resource: "services/api/src/ge_api/services/capabilities.py"
  - resource: "services/api/src/ge_api/routers/health.py"
  - resource: ".env.local.example"
related:
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
  - "okf/runbooks/temporal-server.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/workos-identity-lifecycle.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/architectures/temporal-orchestration.md"
covers:
  - "infra/main-vm/**"
  - "packages/ge-core/src/ge_core/deployment_switches.py"
  - "services/api/src/ge_api/services/capabilities.py"
  - "infra/beast/**"
  - "infra/control-plane/dev/main_vm.tf"
  - "infra/control-plane/dev/deployer.tf"
  - "infra/control-plane/dev/network_app.tf"
  - "infra/control-plane/dev/tests/main_vm.tftest.hcl"
  # The paths this runbook replaced, so their removal is governed here.
  - "infra/hosted-vm/**"
  - "infra/control-plane/dev/hosted_vm.tf"
  - "infra/control-plane/dev/tests/hosted_vm.tftest.hcl"
  - ".github/workflows/release-window.yml"
  # The public coming-soon page on the apex, beside the app it links to.
  - "landing/**"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Main VM

Production is one e2-standard-2 VM, `ge-dev-main`, on the `ge-dev-app` VPC. It egresses
from one reserved address (`terraform output main_vm_egress_ip`, 2026-10-02) and admits
only IAP SSH; there is no Cloud NAT. Compose runs the API, web, one worker, the WorkOS identity sync
from the two images built on beast. Each opens Cloud SQL in-process with IAM login
(`GE_API_CLOUD_SQL_INSTANCE` from `deploy.env`), so there is no proxy or socket. The worker
reaches the Temporal server over VPC peering. A Cloudflare tunnel on the host is
the only way in from the internet, and SSH goes through IAP with OS Login.
Nothing here pulls from Docker Hub. PR 506's friends VM became this machine.

## What runs where

| Piece | Where |
|---|---|
| `startup.sh` | every boot: Docker, jq and the pinned `cloudflared` `.deb`, the scratch disk at `/mnt/ge-data`, `/etc/ge/*.env` and the Temporal pairs from Secret Manager, then `ge-release.service` |
| `ge-release.sh` | `/usr/local/bin/ge-release`, a systemd service that polls `gs://<project>-main-vm-release/release.json` every 30 s and applies each new generation |
| `compose.yaml`, `release.conf` | written at boot to `/opt/ge/compose.yaml` and `/etc/ge/release.conf` (registry, Cloud SQL instance, Temporal endpoint, release bucket); a release reads only its bucket object |
| `ge-web-egress.service` | an nftables table loaded before `docker.service`: `web` (uid 1000, all capabilities dropped, no new privileges) gets DNS from the metadata server but a TCP reset on any other port, so it can never fetch the runtime account's token |
| Temporal pairs | `/etc/ge/temporal/{main-api,main-worker}/`, uid 65532, mode 0400, mounted read-only into the API and worker |
| Logs | Cloud Logging through Docker's `gcplogs` driver, labelled `com.docker.compose.service` |

Terraform delivers the three files as instance metadata, so a changed
`startup.sh` takes effect at the next boot (or `sudo google_metadata_script_runner startup`),
and so does a changed compose file. Releases never go through metadata: the deployer can
write the release bucket and read the VM's guest attributes, nothing else, so it cannot
change `startup-script`. The VM's own account only reads the bucket.

## 1. Apply the VM

Set `main_vm_enabled = true` in `infra/control-plane/dev/dev.auto.tfvars`, run
`mise run control-plane:tf:plan`, review it, and apply the saved plan. The plan adds
the instance, its scratch disk, the empty secrets and the grants below, the release
bucket, the deployer account and its workload identity pool, and a Cloud SQL connections alert at 300. The
first boot stops at the first secret with no version; step 3 reruns it.

## 2. Fill the secrets

Each process presents its own Temporal certificate (see [the Temporal server runbook](temporal-server.md)).
From any checkout with access to the CA:

```
PROJECT=general-envs-poc-20260824 TLS_SECRET_PREFIX=ge-dev-temporal-tls \
  infra/temporal/tls.sh client-secret main-api
PROJECT=general-envs-poc-20260824 TLS_SECRET_PREFIX=ge-dev-temporal-tls \
  infra/temporal/tls.sh client-secret main-worker
```

The key exists only in the script's mode-0700 temp dir before it is added as a
secret version. Rotation is the same command, then a VM restart; replacing the CA
re-mints every client.

- `ge-main-control-plane-env` and `ge-main-web-env`: whole env files, with the names in
  `infra/main-vm/env.example`. The Temporal endpoint, Cloud SQL instance and image
  digests are not in them: the endpoint and instance come from `release.conf`, the digests from each release.
  Leave out `GE_METER__LITELLM_IDENTITY_CREDENTIALS_FILE`, a laptop path: the VM mints gateway
  tokens as the runtime account. `infra/litellm/gcp/poc.auto.tfvars` already lists it in
  `management_invoker_members`, but on 2026-09-29 that stack's live invokers lacked it, so apply
  that stack before turning `legacy_public_management_enabled` off.
- Deployment switches: the control-plane env carries every row of
  `packages/ge-core/src/ge_core/deployment_switches.py` that is `required` or `prod-only`,
  at the value `env.example` shows. `test_deployment_switches.py` fails when the template drifts. To add
  them to an existing version with the values held only in shell variables (bash, from the
  laptop checkout root; `P=general-envs-poc-20260824`):

  ```
  old="$(gcloud secrets versions access latest --secret=ge-main-control-plane-env --project=$P)"
  new="$(printf '%s\n' "$old" | grep -vE '^(GE_HARNESS_VERSIONS_ENABLED|GE_CLI_MODEL_LISTING_ENABLED|GE_AWSBATCH|GE_RUNNER__ALLOWED_LANES|GE_WORKER_MAX_LAUNCHES_PER_TICK)='
         printf '%s\n' 'GE_HARNESS_VERSIONS_ENABLED=true' 'GE_CLI_MODEL_LISTING_ENABLED=true' 'GE_RUNNER__ALLOWED_LANES=["gcpbatch","ec2"]' 'GE_WORKER_MAX_LAUNCHES_PER_TICK=50')"
  old_names="$(printf '%s\n' "$old" | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | sort)"
  new_names="$(printf '%s\n' "$new" | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | sort)"
  printf '%s\n' "$new_names" | grep -vxF "$old_names"   # names added
  printf '%s\n' "$old_names" | grep -vxF "$new_names"   # names removed: expect none
  printf '%s\n' "$new" | gcloud secrets versions add ge-main-control-plane-env --project=$P --data-file=-
  unset old new
  ```
- The EC2 lane (2026-10-02): the worker on this VM runs one Harbor process per `ec2` job and
  drives that trial's AWS VM over SSH, so the control-plane image installs `openssh-client`.
  The four `GE_EC2__*` names come from `terraform output` in `infra/aws-ec2` (the puller from
  `infra/gcpbatch`); the lane needs no AWS key, because the role trusts this VM's service
  account. Readiness refuses the lane until the trial security group admits this VM's
  reserved egress address.
- The runtime account is a token creator on `ge-registry-puller` (`main_vm.tf`), so the
  worker can mint a short-lived registry pull token for a VM outside GCP without a key.
  The retired AWS Batch lane's `ge-main-awsbatch-credentials` secret and its
  `/etc/ge/aws` mount are gone (2026-10-02); the grep above drops a stale `GE_AWSBATCH` line.
- `ge-main-cloudflared-token`: the token of the remotely managed tunnel `ge-main`
  (`13a52107-ddab-4ba1-9558-5614f6f7e2e5`), from Zero Trust → Networks → Tunnels. Its
  only route, `dev.general-environments.ai` → `http://127.0.0.1:3000`, lives in Cloudflare,
  not on the VM; any other hostname gets 404. The main domain is not a tunnel route: it
  is the coming-soon Worker `ge-coming-soon` (`landing/`), which `deploy-landing.yml` deploys
  on every owner merge touching `landing/**` (by hand from `landing/`: `corepack pnpm install
  --frozen-lockfile`, then `corepack pnpm exec wrangler deploy`),
  and which claims `general-environments.ai` as its custom domain. There is no Cloudflare Access app: WorkOS invite-only sign-in is
  the site's one gate, so keep sign-up off (`allowSignUp: false`) in the WorkOS environment
  whose client the web uses. Until the secret has a version, the boot
  script logs that the tunnel stays down and starts everything else. The
  `genenvs.ai`, `www.genenvs.ai` and `www.general-environments.ai` names are
  proxied placeholders that a Single Redirect rule sends to `https://general-environments.ai`
  with a 301, path and query kept.

## 3. Rerun the boot script

```
gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap \
  --command 'sudo google_metadata_script_runner startup'
```

It ends by starting `ge-release.service`, which waits for the first release.

## 4. Release

A release is the Deploy payload `{commit, control_plane, web, alembic_head}`, with
both images named by digest in this project's registry. Build on beast:

```
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py control-plane
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py web
```

The control-plane image carries `okf/research/gateway-smokes.json` in its working
directory `/app`, where the API's registry finds it: without it no harness counts as
gateway-proven and the roster shows most harnesses unavailable. Editing that ledger on
`main` rebuilds and releases the image like a code change.

It also carries the pinned `codex` and `agy` in `/usr/local/bin`, root-owned so they
never self-update. `build_hosted_image.py` stages `ge_core/pinned_clis.toml` and its
stdlib installer, and the image installs and version-checks every row in its own
cached layer above the wheels. A CLI bump is a row edit and a rebuild. The
worker's `cli-model-listing` sweep, on while `GE_CLI_MODEL_LISTING_ENABLED=true`
(a production-only switch), lists users' models with these baked CLIs in a fresh
home per call; it installs nothing and keeps no binary on the data disk.

Then set it by hand (the Deploy workflow calls the same script):

```
GE_RELEASE='{"commit":"<sha>","control_plane":"<ref@sha256>","web":"<ref@sha256>","alembic_head":"<rev>"}' \
  mise run main-vm:release
```

`set-release.sh` writes `release.json` only if its generation is still the one it read,
so a Mac release and a merge's never overwrite each other (the loser exits with
"another release was written"). It waits until the guest attribute
`ge/release-generation` names the generation it wrote, then prints `ge/release`:

- `<commit> healthy`: within 120 s the API's `/health/ready` (Postgres and object storage) and the
  web's `/health` answered `"status":"ok"`, every compose service is running, and none restarted
  during the next 30 s (the worker answers no HTTP, so a startup crash shows only as restarts).
  Unused images are then pruned from the 20 GB boot disk; a rollback pulls by digest.
- `<commit> failed:<service>`: `pull`, `up`, `metadata`, or the service whose health
  check failed or the service that is not running. `/opt/ge/deploy.env.previous` holds the
  release before it; only a rewrite of the identical release (same commit and digests)
  leaves it alone, so a rebuilt commit still records the build it replaced.
- `<commit> refused:<reason>`: the payload named a tag, a repository other than `control-plane`
  or `web` in this project's registry, or no commit sha; nothing ran.
- `<commit> failed:config`: the boot-time `release.conf` or compose file is missing; rerun the boot script.

Every write is a new generation, so setting a failed release again runs it again.

`GE_RELEASE=none` stops the stack (`compose down`) and reports `none stopped`.

### Automatic builds and releases

Three workflows run in turn for every merge:

| Workflow | When | What it does |
|---|---|---|
| Build images | CI's `merged` marker on every push to `main` | on `beast`, builds both images tagged `sha-<commit>` when the images' paths changed since the last production release |
| Migrate database | after Build images succeeds, or `gh workflow run migrate-database.yml` | a merge's run is skipped while `DEPLOY_PAUSED` is `true`; applies `main`'s migrations if any landed since the last applied run, or if the newest run failed |
| Deploy | after Migrate database, or dispatched with `-f release=<sha>` | on `beast`, names both images by digest (reusing the merge's build), writes the release to the bucket, moves beast's orchestrator and checks it stays up for 30 s, records a GitHub Deployment |

Each merge moves production's code and schema together: Migrate runs before Deploy,
because the worker's schema gate needs the exact Alembic head. CI → Build images →
Migrate → Deploy uses all three `workflow_run` levels GitHub allows, so a workflow
chained after Deploy would never start. A merge that changes
neither the images nor a migration (docs, workflows) ends with Deploy finding nothing to
release. The chain runs only for merges by actor `130847618`, because CI's actor carries
through each `workflow_run`, and a failed or skipped Build images stops that merge's
chain (re-run its failed jobs, or dispatch Migrate). To deploy `main` by hand, run
`gh workflow run migrate-database.yml`: it makes the same decision as a merge, so it
asks for the migration approval only when a migration is pending, and Deploy follows
unless `DEPLOY_PAUSED` is `true`.

Once Migrate's `pending` job has decided, Deploy follows even if `DEPLOY_PAUSED` is set
afterwards, because the migration may already have committed; a pause stops the next
merge's chain. An admitted chain that reaches `apply` while paused ships only if its
Alembic head differs from the last release's: a code-only one is skipped, so it cannot
undo a rollback, and a rollback never crosses a migration anyway (`check-head`). When the newest release attempt did not
succeed, the next merge releases `main` again even if nothing changed since the last success.
To roll back, set `DEPLOY_PAUSED=true` first, so the next merge cannot re-release the
head being undone, then run `gh workflow run deploy.yml -f release=<sha of an earlier
production release>`; a rollback dispatch runs while paused. It reuses that release's
recorded digests. Every release, a merge's as well as a rollback, is refused when its
Alembic head differs from the database's: the head at the newest migration run, which
must have succeeded, since a failed run may have committed its upgrade first
([approved migrations](approved-database-migrations.md)). The check also stops a
release when a later merge's migration took the shared queue before it.
Clear `DEPLOY_PAUSED` once the fix is on `main`.

When `main` moves mid-chain:

- Build images, Migrate's `migrate` job (`production-migrate`) and Deploy's `apply` job
  (`production-deploy`) each queue alone. GitHub keeps one waiting run per queue, so a
  newer merge's run replaces a waiting one of the same kind and carries everything,
  because each Migrate decides on everything since the last applied run. Runs that
  decide there is nothing to do never queue, and a Deploy never cancels a waiting Migrate.
  A migration can land while an older release rolls out; that release fails its health
  check and the newer one behind it ships (the owner's trade-off, #532).
- A chain migrates and releases the commit CI tested, never `main`'s tip, which another
  actor may have moved: each run's own `head_sha` is the tip when it starts, so Build's
  and Migrate's run names carry the commit to Deploy. A dispatched Migrate uses `main`.
- Deploy's `apply` queue does not keep merge order, so an automatic release whose commit
  the last successful release, or the newest attempted one (a failed release may already
  have moved the VM), already contains is skipped instead of rolling back
  (`deploy_decide.py superseded`). A rollback is a dispatch and is never skipped.
- A migration waiting on approval refuses once another merge moves `main`. Releases
  then wait, since the newest migration run failed; the next merge's Migrate, or a
  dispatch once `main` is quiet, migrates again and asks for approval again.

Deploy reuses the merge's `sha-<commit>` digest when the registry says it exists, builds
when it answers "not found", and stops on any other registry error rather than overwrite
the tag. The root `pyproject.toml` and `.python-version` count as deployable, since the
image build and beast's `uv sync` read them.

Set up once:

1. Register beast as a repository runner with the label `beast` (Settings → Actions →
   Runners), running as the user that owns `~/ge-release`, with `docker buildx`, `uv`,
   `gh`, `gcloud` and `jq` on its path and `gcloud auth configure-docker us-east1-docker.pkg.dev`
   done for the pushing account.
2. Create the environment `production` and set the repository variables from
   `terraform output`: `GCP_DEPLOY_WORKLOAD_IDENTITY_PROVIDER`
   (`deploy_workload_identity_provider`), `GCP_DEPLOYER_SERVICE_ACCOUNT`
   (`deployer_service_account`), `MAIN_VM_INSTANCE`, `MAIN_VM_ZONE` and
   `MAIN_VM_RELEASE_BUCKET` (`main_vm_release_bucket`).
3. Keep `DEPLOY_PAUSED=true` until cutover step 6.

## 5. Cut over from the laptop

1. Count non-terminal `job_submissions` by lane. Docker jobs finish or are cancelled on
   the laptop; gcpbatch jobs keep running and the VM worker adopts them.
2. Stop the laptop's API, worker and orchestrator, and confirm with the Temporal CLI that
   no poller remains on the laptop deployment's control queue.
3. `ge-ingest credentials migrate-store --from file --to kms`. The Batch worker needs no
   vault entry: `GE_GCPBATCH__WORKER_SERVICE_ACCOUNT` names the account it impersonates.
4. `ge-ingest storage-sync --from-root <the laptop's local store root> --referenced-only`
   until it exits 0: nothing referenced is missing, corrupt or mismatched.
5. `ge-ingest retag-deployment --from local --to prod` moves the laptop's rows to the VM's
   deployment (`--dry-run` counts them first).
6. Set `DEPLOY_PAUSED=false` and run `gh workflow run migrate-database.yml`; Deploy
   follows it and releases `main`. The VM worker
   takes the control lease for `prod`, ensures its Schedules and starts its dispatcher.
7. Bind the owner's WorkOS subject to `dev-admin` with the owner-mapping script
   ([identity lifecycle](workos-identity-lifecycle.md)); never by email.

**Rollback.** Before step 3 nothing has changed: restart the laptop services. From step 3 on,
undo what was done, newest first:

1. After step 6: release `none` and wait for `none stopped`, so no `prod` dispatcher or sweep runs.
2. After step 5: let `prod`'s in-flight jobs finish or cancel them (`retag-deployment` refuses
   in-flight rows), then `ge-ingest retag-deployment --from prod --to local`, `--dry-run` first.
   It hands every row, including jobs the VM created, back to the laptop's deployment.
3. `ge-ingest credentials migrate-store --from kms --to file` rewrites the references back;
   the file vault was never modified, and any secret registered after cutover is copied back.
4. Restore the credential ref and restart the laptop from the `.env` saved at step 2.

## 6. Logs and access

- Logs: Cloud Logging, `resource.type="gce_instance"`, filtered on the container's
  `com.docker.compose.service` label, which the `gcplogs` driver copies into each entry.
  `mise run main-vm:logs` streams them into `logs/prod-<service>-<date>.log` beside the dev
  logs, resuming where the last run stopped (`GE_LOGS_SINCE` sets how far back a first run starts,
  default `10m`, for example `2h`;
  delete `logs/.prod-logs-*.json` to start fresh), and `mise run main-vm:logs:prune` deletes
  those older than 14 days, then the oldest until the rest fit 2 GB. Cloud Logging keeps
  what a deploy's container replacement drops from `docker logs`.
- Shell: `gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap`.
- Release state: `gcloud compute instances get-guest-attributes ge-dev-main --zone us-east1-b --query-path=ge/`.

## 7. Acceptance

- A signed-out visitor at `/`, `/benchmarks` or any other page sees only the sign-in page,
  and `/api/ge/datasets` answers 401 (sign-in required since 2026-09-30).
- The owner invites a friend's email from Settings → People; the friend signs in with a
  code, Google or GitHub and arrives as a contributor.
- A gcpbatch trial launched from the hosted UI is graded; the docker lane shows the
  allowlist reason.
- Cloud Logging shows entries labelled `api`, `web`, `worker` and `identity-sync`.
- The API's startup log has no `capability off:` line, and an admin's
  `GET /health/capabilities` lists nothing `off` (below).

## Deployment switches and the capability report (2026-09-30)

Every hidden control a deployment turns on is a row in
`packages/ge-core/src/ge_core/deployment_switches.py`: `required` (dev and prod),
`prod-only`, `dev-only` or `off`, each non-required row with its reason, and an exact
template value where it is not a secret. Tests hold both `infra/main-vm/env.example` and
`.env.local.example` to the rows and fail when a new bool control defaulting off has none,
so the next switch costs one row. At startup the API logs one `capability off:` warning per
switch that should be on, CLI a model catalog needs that is missing from `PATH`, and Harbor
install that cannot prove its pin (the chain is in `okf/architectures/harbor-fork-chain.md`,
manifest `/opt/ge/harbor-wheels.json`); lanes and platform catalogs follow from a background
task. `GET /health/capabilities` (admins only) returns the same list plus harness-registry
admission; `/health/ready` stays generic. On the VM, docker is `off_by_design`.

## Beast's dataset worker

Dataset publish, image builds, catalog sync and the submit-time registry probe run on
beast's orchestrator, natively, because image builds need beast's docker. It runs from
`~/ge-release`, a worktree of beast's checkout pinned to the release commit
(`git worktree add --detach ~/ge-release <commit>`, then `uv sync --frozen`, with `.env`
symlinked from the checkout; `release.sh` makes the link when it is missing and keeps a
`.env` written there), so development on beast never changes what it runs. The Actions
runner has no login session, so `release.sh` points `systemctl --user` at
`/run/user/<uid>`, which lingering keeps alive.

It reaches the hosted server over the tailnet with its own `beast-orchestrator` pair
(`tls.sh client beast-orchestrator ~/.config/ge/temporal`). Put the overrides in
`infra/beast/env.example` into `~/.config/ge/orchestrator.env`. It names environment `prod`
with OIDC identity, because a `local` stack refuses the hosted endpoint and a deployed one
refuses `dev_header`. It also sets `GE_API_TAXONOMY_FALLBACK_TRANSPORT=subscription`, so
taxonomy classification falls back to the `agy` then `codex` CLIs logged in on beast and
Jev is the only paid call. `release.sh` installs both at their pinned versions into the
release worktree's `.ge-data/tools/clis/bin`, the unit puts that directory first on
`PATH` and sets `AGY_CLI_DISABLE_AUTO_UPDATE=1`, and the logins stay in beast's own
`~/.gemini` and `~/.codex`. Then install the user unit:

```
install -D -m 0644 infra/beast/ge-dataset-orchestrator.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"   # start the user manager at boot, not only at login
systemctl --user daemon-reload && systemctl --user enable --now ge-dataset-orchestrator
```

Only one orchestrator may point at the hosted namespace, because the dataset queue is
shared, not per deployment. With no poller on it, catalog sync answers 503 and liveness
fails open.

## Scratch disk use (2026-09-29)

The API on this VM no longer writes task bundles to `/mnt/ge-data/bundles` on
submit, on the trial page or for drafts and forks: it reads task files through
their manifests, and since SN-U7 it serves trial artifacts from their stored manifests
with no cache, so nothing of a run is written there. A worker preparing local-lane jobs
would write bundles, bounded by `bundle_cache_max_bytes` (16 GiB), but this VM runs none
(below).

## What the main VM does not run

The VM has no docker worker, so task and draft gates and draft image builds answer 409
there; run them on a local stack. Dataset pipelines and image builds run on beast's
orchestrator.
