---
type: runbook
title: "Runbook: Main VM"
description: "Mint the VM's Temporal certificates, fill its secrets, apply it, release through its bucket, and cut production over from the laptop."
resource: "infra/control-plane/dev/main_vm.tf"
status: draft
timestamp: "2026-10-12T02:10:00Z"
tags: [hosting, operations, gcp, temporal, cloudflare]
verified:
  by: "claude/deploy-plugin-job"
  at: "2026-10-12T11:30:00Z"
  details: "Deploy's plugin job (2026-10-12, PR 854 follow-up): the plugin-run paragraph and the hand-release note say the job's name and region come from the VM's metadata, not the workflow. Earlier: Plugin-run settings from Terraform (2026-10-12): the release-result list says a boot rerun's re-apply keeps deploy.env.previous, and the plugin-run paragraph says the deployer reads the ge repository and now says the worker gets its project and account from VM metadata through release.conf and deploy.env, not the env secret, and that the job's name and region come the same way, an empty one keeping the worker's default. Earlier: Manual release (2026-10-12, PR 827 review): after the GE_RELEASE example, says a hand release moves the VM only and gives the job update Deploy runs. Earlier: Plugins root (2026-10-12, PR 827 review): the image paragraph names run_plugins.plugins_root() and GE_PLUGINS_ROOT from the process environment instead of Settings.plugins_root, and says each plugin ships only plugin.toml and src/. Earlier: Plugin-run image (2026-10-11): the release section adds plugin_run to the payload, the plugin-run build row and the ge-plugin-run job paragraph; the workflow table names three images. Earlier: In-app plugins (2026-10-11): the image paragraph says /app also holds packages/plugins, read through Settings.plugins_root. Earlier: Staging delete (2026-10-10): step 1 gains a paragraph on the cas_staging_delete binding (objectUser under an IAM condition on staging/ for ge-dev-runtime and ge-poc-storage, the latter kept with the VM off) and its targeted apply. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): adds a Developer access section: the exact issuer form both templates carry, the pointer to CONTRIBUTING.md, and that beast's release .env and its worker's EnvironmentFile are two configurations. Earlier: No OS temp folder in tooling (2026-10-05): the release paragraph says where set-release.sh keeps its response and token files. Earlier: Node 24 (2026-10-05): the web image installs .nvmrc's Node release from nodejs.org on the registry's python bookworm-slim base, checked against images/web/node-releases.json; .nvmrc is deployable. Earlier: Serves in compose (2026-10-05, PR 727 review): GE_WORKER_SERVES is set in the compose file's worker service, and the host-state section says what a purge does for rows whose folder is on the detached disk. Earlier: Read-only root (2026-10-05, PR 727 review): the host-state section adds the read-only root filesystem and TMPDIR. Earlier: No host state (2026-10-05): the scratch-disk section is replaced by the tmpfs scratch folder, the worker's queues and what the disk still holds; the CLI-home sentence names /run/ge. Earlier: EC2 lane retired (2026-10-05): the secret-rewrite command sets gcpbatch alone and also drops GE_EC2__ lines; the EC2 bullet is replaced by what left and what stayed; the registry-puller bullet is folded into it. Earlier: Landing deps (2026-10-05): wrangler 4.132.0 -> 4.135.0 in landing/package.json and its lockfile; the merge redeploys ge-coming-soon through deploy-landing.yml with that wrangler. The deploy paragraph names no wrangler version, so its text is unchanged. Earlier: Runner trust provisioning (2026-10-04): read the boot table and trust sections against startup.sh, runner_trust secret resources and runner-publications.md; the VM fetches only its two halves before Compose changes. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; Jev decides (2026-10-03): the beast paragraph says the template sets GE_API_TAXONOMY_FALLBACK_TRANSPORT=none and no fallback model runs; read against infra/beast/env.example, settings.taxonomy_fallback_transport and DatasetActivities._taxonomy_fallback_route; test_beast_template_selects_no_taxonomy_fallback passed. Earlier: OKF sweep (2026-10-02): the Cloud SQL sentence names the API, worker and identity sync (web uses no database); main_vm_enabled is described as already set; the failed:<service> list drops metadata for config and compose; the switches snippet is scoped to the four rows it adds. Review fix (2026-10-03): the verified entry had duplicate details, method and status keys, so the parser read the older entry; they are merged into one."
  method: "Read both sentences against deploy.yml's Point the plugin-run job step and deployer.tf; test_the_plugin_job_is_found_where_terraform_put_it and main_vm.tftest.hcl deployer_contract failed before and pass after. The rest of the runbook was not re-read. Earlier: Read the rollback sentence against ge-release.sh (released, cmp) and test_reapplying_the_same_release_with_new_config_keeps_the_rollback_target (red then green); the deployer sentence against plugin_run.tf deployer_reads_images, plugin_run.tftest.hcl (red then green) and the 2026-10-12 audit log (ge-dev-deployer denied on ReplaceJob). Read the paragraph against main_vm.tf (ge-plugin-run-service-account), startup.sh (release.conf lines), ge-release.sh (deploy.env lines), compose.yaml (worker environment) and env.example; test_main_vm_compose, test_ge_release_watcher_script and main_vm.tftest.hcl failed before and pass after. The rest of the runbook was not re-read. Earlier: Read the manual-release sentence against set-release.sh (it writes the payload to VM metadata), ge-release.sh (it pulls control_plane and web only) and deploy.yml's job step. Earlier: Read the image paragraph against run_plugins.plugins_root (environment override, cwd walk), build_hosted_image._plugin_paths and test_the_image_ships_only_what_a_plugin_runs_from. Earlier: Read the release section and table against build_hosted_image.IMAGES (plugin-run row, base_tag), images/plugin-run/Dockerfile, build-images.yml, deploy.yml (payload and job step), plugin_run.tf and env.example; terraform test passed in infra/control-plane/dev and infra/gcpbatch. Earlier: Read it against build_hosted_image._stage_app's paths, config._default_plugins_root and test_the_image_ships_the_in_app_plugins_where_settings_find_them; the rest of the body was not re-read. Earlier: Staging delete (2026-10-10): read the paragraph against main_vm.tf, tests/main_vm.tftest.hcl (fails without the resource, passes with it), the targeted plan (2 to add, 0 to change, 0 to destroy), the apply output and gcloud storage buckets get-iam-policy afterwards. The rest of the runbook was not re-read. Earlier: Agentic headline (2026-10-10): checked only the hero and Open Graph description in landing/public/index.html; both say Build agentic workflows. No deployment or broader runbook verification. Earlier: Workflow copy (2026-10-08): read the service introduction in landing/public/index.html; it now explicitly invites existing tasks or workflows. Source-only wording check; no broader deployment or runbook verification. Earlier: Landing teaser (2026-10-08): read landing/public/index.html, styles.css and landing/README.md for the two community and bespoke-service paths, reviewed evaluation loop, Coming soon status and developer sign-in. No signup or sales form was added. Browser and deployment verification were not performed; the rest of this runbook was not reverified. Earlier: Scoped PR 760 runbook correction: read Skill2Env conversion prerequisites against Skill2EnvSettings.missing, creator_image and the runtime setup. Conversion reuses the ordinary runner image and account; Codex image, phase images and phase accounts are optional overrides. Live GCP isolation acceptance remains pending. Preserved main onboarding passages and their prior evidence without claiming a new verification. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the new Developer access section against infra/main-vm/env.example and infra/beast/env.example (client-specific issuer line), scripts/setup_local_workos.py (issuer built from the client ID), infra/beast/ge-dataset-orchestrator.service (EnvironmentFile) and a read-only SSH listing on beast (~/ge-release/.env resolves to the development checkout's .env; the unit reads ~/.config/ge/orchestrator.env). The deployed issuer value is the 2026-10-01 check the text dates; it was not read again. The rest of the body was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): read against infra/main-vm/set-release.sh (mktemp under ~/.cache/ge-ops, removed by its trap; the loop that clears a file whose owner pid, kept in its name, is no longer running, and the find that clears any a day old) and infra/temporal/tls.sh. Earlier: Read against images/web/Dockerfile, images/web/fetch_node.py, scripts/build_hosted_image._stage_web and deploy_decide.DEPLOYABLE after rebasing onto #733; built on beast without pushing and ran beside the production image: same HTTP statuses, node v24.21.0, uid 1000. Earlier: Serves in compose (2026-10-05): read against compose.yaml (worker environment), env.example (no such line), run_purge._local_target (None outside data_root, so zero local bytes and purged_at set) and a read-only count of rows by output_dir root at 22:10 UTC. Earlier: Read-only root (2026-10-05): read against compose.yaml (read_only, TMPDIR) and LocalHarborRunner.__init__ (no mkdir); on the VM's engine a throwaway offline container with a read-only root refused writes to /home/ge, /tmp and /app, rolled a spooled temp file into /run/ge and left it empty, and without TMPDIR Python found no temp folder; docker diff on the three live containers after 56 minutes showed no file written outside their mounts. Earlier: No host state (2026-10-05): read against infra/main-vm/compose.yaml (tmpfs on the shared anchor, no /mnt bind), env.example (GE_DATA_DIR, GE_WORKER_SERVES), control_plane_allowlist.toml (three SCRATCH rows) and ge_worker/main.py; the tmpfs options were run on the VM's engine (29.8.0) in a throwaway offline container as uid 65532 (write and exec passed); the disk contents and memory figure are a read-only look on the VM the same day. Earlier: EC2 lane retired (2026-10-05): read against images/control-plane/Dockerfile (no openssh-client; uid 65532 keeps its passwd entry), infra/main-vm/env.example and infra/control-plane/dev/main_vm.tf; the command's grep expression was run against a sample env file holding GE_EC2__ROLE_ARN, GE_AWSBATCH and GE_RUNNER__ALLOWED_LANES lines and kept only the unrelated line. Earlier: Read the coming-soon Worker paragraph against deploy-landing.yml and landing/package.json; wrangler 4.135.0 dry-run deploy from landing/ read 5 asset files, 0.34 KiB upload, no bindings, exited before upload. Earlier: Production signer activation (2026-10-04): existing ge-dev-temporal serves both ge-runner-images poller types as 35777@ge-dev-temporal. Matching Secret Manager signer trust, VM metadata controller credential renewal, private registry inspection, Cloud Build list access and enabled signer/release timer passed live. Main API readiness and worker state/restart count passed. Three real-Git Linux release checks passed after failing on prior scripts; systemd rejected the old SSH assignment and accepted the corrected unit. Mac signer remains disabled. No new trial, reboot or whole-note verification is attested. Earlier: Existing-host signer (2026-10-04): read only the added signer placement and Mac-independence passages against controller_credentials, fetch_trust and the systemd/provision/release assets. Optional impersonation failed on prior code; 210 focused runner controller, executor, admission, registry, trust-fetch and role checks passed. This entry does not attest production startup, release automation or the whole note. Earlier: Optional daily build limits (2026-10-04): read only the added signer-limit paragraph against RunnerCloudBuildSettings, claim_build_budget and env.example. Three regressions failed before the change; all 188 focused publisher checks passed afterward. No VM config, live build, trial or whole-note verification is attested by this update. Earlier: Rename rollback review fix (2026-10-04): 40 focused Python checks and 7 Terraform plan tests passed. Real Linux execution of the exact boot function with synthetic old/new PEMs and a failing private rename restored existing trust or removed first-boot public trust; staging was cleaned in both cases without using production keys. Applied only the inspected startup metadata update and reran startup. Live startup SHA256 d5812ed14fb90517857b0465d00cb47254864a97657306ed64702c6684938158 matched the checked source; readiness, worker admission signatures, ownership, secret permissions and watcher conditions passed again. Earlier: Boot-order review fix (2026-10-04): 38 focused Python checks and 7 Terraform plan tests passed. Real systemd diagnostic units using the rendered release unit verified ordering, nonblocking restart and the failed-provisioning gate, without rebooting production. Applied a guarded startup-metadata-only plan and executed startup; live startup SHA256 986d00b385163adfe6c0b817d688b777f3ae428f8a4c9bf43b8b0a0327e4d30b matched the checked source. Live readiness, worker UID65532 admission signatures, secret permissions and active watcher conditions passed; OpenSSL remained at the base security version. Missing-CLI installation resolved the June pin in an isolated apt simulation. Earlier: Executed the boot function with real Ed25519 PEMs: success, missing either secret and malformed either PEM; 34 focused tests passed. Terraform validation and all 7 main-VM plan tests passed; the exact IAM set excludes signer halves. Four live secret versions were uploaded and byte-matched to protected local files. Applied only VM metadata and its two read grants, reran metadata startup: health/ready reported database/object storage ok; actual worker UID65532 loaded its mode-0600 mounted key and signed a request verified against the public counterpart, with no jobs submitted. Directory-bind and secret-retention review fixes are checked separately before their rollout. Earlier: Scoped admission-key check (2026-10-03): read the new distribution paragraph against runner_publication_keys.py --purpose admission, infra/runner-builder/env.example and runner_build_admission.py; Beast receives public verification only. Admission-signature and key regressions passed in the 450-test focused run; key installation is not attested. Earlier: OKF sweep (2026-10-02): read the overview, step 1, switches and release-result passages against infra/main-vm/compose.yaml, ge-release.sh, env.example and infra/control-plane/dev/dev.auto.tfvars and variables.tf. Review fix (2026-10-03): parsed the frontmatter with a YAML loader and confirmed the sweep entry is the one read. Earlier: U9 (2026-10-02): read the switch section against deployment_switches.py (new OFF row with reason) and test_deployment_switches.py (both templates still pass with the row absent). Earlier: OKF sweep (2026-10-02): read the overview, step 1, switches and release-result passages against infra/main-vm/compose.yaml, ge-release.sh, env.example and infra/control-plane/dev/dev.auto.tfvars and variables.tf. Review fix (2026-10-03): parsed the frontmatter with a YAML loader and confirmed the sweep entry is the one read. Earlier: Read the EC2 lane item against images/control-plane/Dockerfile (groupadd/useradd before USER 65532:65532) and compose.yaml (worker has no user: override); test_the_control_plane_user_has_a_passwd_entry_and_home red then green. Earlier: Stored CLI lists, cleanup (2026-10-02): the image paragraph says codex and agy are baked at their newest release from baked_clis.toml, picked up at the next image build after a release; read against baked_clis.py, build_hosted_image.py _stage_clis, the control-plane Dockerfile CLI layer, pinned_clis.py (member rule), adapters/model_catalogs.py, capabilities.py and mise.toml; baked rows resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image."
  status: pass
sources:
  - resource: ".github/workflows/build-images.yml"
  - resource: ".github/workflows/release-healer.yml"
  - resource: ".github/workflows/release.yml"
  - resource: ".github/workflows/migrate-database.yml"
  - resource: ".github/workflows/deploy.yml"
  - resource: "scripts/dispatch_sandbox_bake.py"
  - resource: "scripts/sandbox_bake_transport.py"
  - resource: "scripts/build_hosted_image.py"
  - resource: "scripts/hosted_build_record.py"
  - resource: "scripts/retry_network.sh"
  - resource: "scripts/sync_vm_startup.sh"
  - resource: "scripts/zero_runtime_inputs.py"
  - resource: ".github/workflows/deploy-landing.yml"
  - resource: "scripts/prod_logs.py"
  - resource: "images/control-plane/Dockerfile"
  - resource: "images/web/Dockerfile"
  - resource: "images/web/register.mjs"
  - resource: "infra/main-vm/compose.yaml"
  - resource: "infra/control-plane/dev/alerting.tf"
  - resource: "infra/main-vm/env.example"
  - resource: "infra/main-vm/startup.sh"
  - resource: "infra/main-vm/ge-release.sh"
  - resource: "infra/main-vm/set-release.sh"
  - resource: "scripts/release_report_wait.py"
  - resource: "infra/control-plane/dev/release_events.tf"
  - resource: "infra/beast/release.sh"
  - resource: "packages/ge-core/tests/test_beast_release_decisions.py"
  - resource: "infra/beast/ge-dataset-orchestrator.service"
  - resource: "infra/beast/env.example"
  - resource: "infra/beast/ge-release-healer.service"
  - resource: "infra/beast/arm-release-healer.sh"
  - resource: "scripts/release_healer.py"
  - resource: "infra/temporal/tls.sh"
  - resource: "infra/control-plane/dev/main_vm.tf"
  - resource: "infra/control-plane/dev/deployer.tf"
  - resource: "infra/control-plane/dev/network_app.tf"
  - resource: "infra/control-plane/dev/tests/main_vm.tftest.hcl"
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
  - ".github/workflows/release.yml"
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
only IAP SSH; there is no Cloud NAT. Compose runs the API, web, the main worker (the shared, control and imports queues), `score-worker` and `finish-worker` (one queue each)
from the two images built on beast. The WorkOS identity sync is a row of the main worker's reconcile loop, with no container of its own. The API and every worker each open Cloud SQL
in-process with IAM login (`GE_API_CLOUD_SQL_INSTANCE` from `deploy.env`), so there is no proxy
or socket; web talks only to the API. The login's token calls run in a thread, and each
connection opened logs a `cloud_sql_connect` line (`okf/architectures/gcp-control-plane.md`). The worker
reaches the Temporal server over VPC peering. A Cloudflare tunnel on the host is
the only way in from the internet, and SSH goes through IAP with OS Login.
Nothing here pulls from Docker Hub. PR 506's friends VM became this machine.

## Optional Zero pilot

The deployment registry treats Zero as optional and default-off. Its template sample
is commented out; a pilot reports on when explicitly enabled with a usable signing key.
The static report also applies the token route's signing-key gate and reports its
refusal when the key is absent or too short; it does not prove replica health.

`zero_enabled` defaults off and declares a separate `ge-dev-zero` VM; the main VM remains the API/web/worker host. Production runs the pilot. `infra/control-plane/dev/dev.auto.tfvars` sets `zero_enabled = true` and the repository variable `NEXT_PUBLIC_GE_ZERO_URL` is set (both 2026-10-19, #1086). Its reviewed tunnel route may send only Zero's `/sync/*` traffic to the pilot's private address on port 4848. The pilot's Node launcher owns its Cloud SQL connector and protected Unix-socket driver adapter; the API and worker retain their existing connector setup. See [Zero display sync](../architectures/zero-display-sync.md) and [pilot operations](../../infra/zero/README.md) before enabling that route or changing Cloud SQL logical decoding. The API runtime requires `GE_API_ZERO_ENABLED=true` and a separate signing secret of at least 32 bytes. The web image builder forwards `NEXT_PUBLIC_GE_ZERO_URL` only when set; its build context includes shared Zero schema/query sources plus the handler and body reader imported by the API route test, with dependencies resolved from the web package. An absent URL leaves browser sync off. The Zero image is built by each merge's Build images; a release's Deploy writes `zero.json` to the release bucket, whose notification wakes the Zero VM's release agent (`infra/zero/ge-zero-release.sh`, read-only on that one object; a pass that did not finish, or a failed pull, is tried again after 30 s). Since 2026-12-18 `set-zero-release.sh` stops that agent over IAP SSH under its swap lock before the write and restarts it after, so its start pass reads `zero.json` even when a container took the wake. On a forward release Deploy waits for the Zero VM to publish that it runs the new image (`ge-dev-zero-release-reports`, a topic only the Zero VM may publish to) before it releases the main VM, and a failed Zero rollout fails the release; a rollback releases the main VM first and Zero after it, which only warns. The agent swaps between `zero-blue` (`14848`) and `zero-green` (`24848`), switches host traffic on `4848` atomically via `nftables`, reports `running` before retiring the old container and its working directory, and runs `docker image prune -af` before each pull and after retiring the old container, so the VM holds the running image and the one it is swapping to; a failed prune is logged and never fails the swap. On 2026-11-16 it had removed none: 362 images filled the 20 GiB boot disk, the pull of Zero 1.11.5 ended `no space left on device`, and Deploy 43978726847 stopped at its Zero step. A standby whose readiness wait fails writes its container log to the journal and waits once more (STA-162, 2026-12-01) before leaving the active slot and `4848` redirect untouched. A `startup.sh`, release agent, Compose, or `start.sh` change reaches `ge-dev-zero` through the release's `terraform` job with no hand step (2026-12-02, STA-197): `zero.tf` hashes the boot-read metadata into `ge-startup-hash`, and `scripts/sync_vm_startup.sh` compares it with guest attribute `ge/startup-hash` and reruns `sudo google_metadata_script_runner startup` over IAP SSH before `apply` starts; a matching hash skips SSH, and `startup.sh` stamps `ge/startup-hash` only after installing the files atomically and restarting the release agent ([pilot operations](../../infra/zero/README.md)).

The web build stages `services/zero/src` whole, as the Zero image does, so a shared
file the web starts importing needs no list edit; Next builds
only what the web imports. The same release converges the Zero publication (Migrate) and rolls out
the Zero image (Deploy's `zero.json`); until both land, the browser reads over REST.

Zero's image is tagged `content-<sha256>` (2026-11-16), a hash of its runtime inputs (since 2026-12-01, `STA-165`: `package-lock.json`, `.nvmrc` and Node installer inputs raw, `package.json` dependency/type/imports/lifecycle fields, comment-stripped `services/zero/src` files, and its raw `Dockerfile` and ignore file as checked out) and of the
`ca-certificates-bundle` file Alpine's index serves when the build runs, read with the base image's
own `apk fetch --stdout`. Build reuses that tag when its digest matches the preceding Build record, then adds
its own `sha-<commit>` tag. If the Zero VM already runs that digest, it keeps its container.
Public-only Deploy finds that `sha-` tag and reuses it without reading the Alpine
index. Paired Deploy takes the Zero digest from the selected release record.
On 2026-11-15 all 46 releases recreated Zero, each about 30 seconds from `Recreate` to
`Healthy` (`journalctl -t ge-zero-release` on the VM). A new Alpine bundle changes the hash, even
one republished under the same version, so the next release builds and swaps Zero even when no
Zero file changed. The build installs only that file: the Dockerfile fetches it again and checks
its SHA-256 against the one the tag hashed (the `GE_APK_SHA256_CA_CERTIFICATES_BUNDLE` build arg)
before `apk add`, so the image holds the bundle its tag names. If Alpine replaces the file between
the script's read and the build's, the check fails the build; the script reads the file again and
builds once more under the new tag, and a second failure fails the Zero build.
Build images warns and omits the failed Zero image from its record. Public-only
Deploy tries to build it again. Paired Deploy keeps the empty Zero reference.
When Zero is enabled, an empty reference stops a forward release at the Zero
step before the web ships. A paired release then needs a Build with a Zero digest.

When `scripts/build_hosted_image.py` receives `--hosted-dir`, `--hosted-sha` and optional `--hosted-profile` (default `production`), the combined images (`control-plane`, `web`, `zero`) compose from that exact public+private commit pair while `runtime` and `plugin-run` ignore the hosted flags and stay byte-identical to standalone public builds. In paired mode, `control-plane` patches only the `if __name__ == "__main__":` tails of `ge_api.serve`, `ge_api.cli`, `ge_worker.main` and `ge_worker.billing_job` inside the staged wheels (keeping `main(...)` callable with no recursion and failing staging if any tail drifts), archives `ge_hosted/` at `--hosted-sha`, assembles both Alembic branches through the private checkout's `scripts/assemble_migrations.py`, has its `scripts/stage_team_harness.py` put the team-harness wheel in the staged `team/` folder, passes `GE_HOSTED_PROFILE` into `images/control-plane/Dockerfile` (which registers `/app` via `ge_hosted_app.pth` and verifies `ge_hosted.{api,billing_job,cli,serve,worker}` imports at build time), and emits top-level `alembic_head` (sorted effective heads read from the assembled `HEAD` file, comma-joined), `private_commit`, `hosted_profile` and (in `--build-record` mode) `build_private_commit` on its JSON row; standalone public rows keep their existing shape. Paired `web` and `zero` stage through the private checkout's `scripts/assemble_web_zero.py`, always with `--core-sha` and then `--live` when `--allow-dirty` (`--live` stages both working trees, and public HEAD must equal `--core-sha`) or `--private-commit` otherwise, hashing the composed `web` context and normalized staged `zero` inputs respectively so a web-only hosted change leaves `zero`'s tag unchanged. Paired builds never take the public-only `commit_tag` reuse shortcut and verify `hosted_profile`, `build_private_commit` and `alembic_head` on `--build-record` reuse.

The tag is trusted because only the project's owners and editors can write the `ge` registry, and each
of them can already write `zero.json`, which picks Zero's image. A record of built digests in the
release bucket would have those same writers, so none is kept. Checked on 2026-11-16 with read-only
commands:

- The repository's own bindings grant only `artifactregistry.reader`:
  `gcloud artifacts repositories get-iam-policy ge --location us-east1 --project general-envs-poc-20260824`.
- Registry write comes only through the project's `roles/owner` (the project owner's user account)
  and `roles/editor` (the Compute Engine default service account):
  `gcloud projects get-iam-policy general-envs-poc-20260824`.
- Owners and editors write the release bucket through its legacy bindings:
  `gcloud storage buckets get-iam-policy gs://general-envs-poc-20260824-main-vm-release`.
- Build images runs on `beast` as the project owner's user account: `gcloud auth list` there.

## Developer access

The control-plane and Beast templates require the exact client-specific WorkOS
issuer, `https://api.workos.com/user_management/<workos-client-id>`, matching the
configured client ID. The deployed control-plane value was checked on 2026-10-01;
the API base URL with a trailing slash is not the token issuer.

New contributors use WorkOS on the hosted app and locally; follow
[Contributing](../../CONTRIBUTING.md) for the shared database, GCS/KMS and optional
Beast setup. Local stacks use loopback Temporal and unique deployment names.
They do not receive the main VM's deployment secrets or hosted Temporal keys.

Beast's release `.env` is a symlink to its interactive checkout's `.env`.
The dataset worker's systemd `EnvironmentFile` overrides identity and Temporal
for hosted operation. Treat those as two configurations; copying the symlinked
file alone does not reproduce the production worker.

## What runs where

| Piece | Where |
|---|---|
| `startup.sh` | every boot: Docker (its release key checked against the pinned SHA-256 before apt trusts it), jq, OpenSSL and the pinned `cloudflared` `.deb`, the scratch disk at `/mnt/ge-data`, environment files, runner trust and Temporal pairs from Secret Manager, then `ge-release.service` |
| `ge-release.sh` | `/usr/local/bin/ge-release` reads `release.json` at startup and after each batch on `ge-dev-main-release-changes`. The runtime account shared with `ge-billing` can acknowledge these wakes and publish to `ge-dev-main-release-reports`. Under the pass lock, the agent retries reports from `/opt/ge/release.owed` before reading the object. It appends new reports and sends up to 1,000 per request through curl's stdin. After each successful publish it replaces the queue with the remaining lines. A failed replacement can cause redelivery. The agent skips torn lines. If both append and direct publication fail, the agent retries the in-memory report before reading another generation. Restarting loses that copy. Failed pulls and unfinished passes retry after 30 s by default. See [ADR-0011 decision 7](../adrs/adr-0011-main-vm-hosting.md) for deadlines and restart behavior. |
| `compose.yaml`, `release.conf` | written at boot to `/opt/ge/compose.yaml` and `/etc/ge/release.conf` (registry, Cloud SQL instance, Temporal endpoint, release bucket); a release reads only its bucket object |
| `ge-web-egress.service` | an nftables table ordered before `docker.service`. The `web` container (uid 1000, all capabilities dropped, no new privileges) gets DNS from the metadata server but a TCP reset on any other port at both metadata addresses (`169.254.169.254` and `fd20:ce::254`), blocking access to the runtime account's token. The interface is IPv4-only today, so the IPv6 rule is preventive until the subnet gains IPv6 |
| Temporal pairs | `/etc/ge/temporal/{main-api,main-worker}/`, uid 65532, mode 0400, mounted read-only into the API and worker |
| Logs | Cloud Logging through Docker's `gcplogs` driver, labelled `com.docker.compose.service` |

On reboot, Docker can restore the API and workers while `startup.sh` runs. Web stays down
because its read-only Compose config needs `/run/ge-startup-ready`, which disappears on
reboot. Startup creates the file after loading the nftables rules and finishing provisioning.
The release watcher then starts web when it applies the current release. Docker can restart
web after a crash under `unless-stopped` while the file exists. If the nftables load fails,
repair it and rerun the boot script.

For each Temporal client, startup parses the staged certificate and private key with OpenSSL
and compares their public keys before replacing that client's files. A missing, malformed or
mismatched half leaves the installed pair in place. A failed or empty read of the registry
host, project ID, Cloud SQL instance, Temporal endpoint or release bucket preserves
`release.conf`. Either failure leaves the watcher stopped. The plugin account, job and
region remain optional.

If the Docker key check fails after a rotation, run `curl -fsSL https://download.docker.com/linux/debian/gpg | sha256sum` and `gpg --show-keys` on the downloaded key, put the digest in `DOCKER_GPG_SHA256` and the fingerprint in the comment beside it, then rerun the boot script.

Terraform delivers the three files as instance metadata. A change to any of them reaches the
VM only after a Terraform apply, and then at the next boot or through the VM step that kind of
change needs ("After a merge that changes the VM's config" under step 3). Releases never go through metadata: the deployer can
write the release bucket, read the VM's metadata and receive its release reports. Its VM
role cannot change `startup-script`. The VM's own account only reads the bucket.

The control-plane digest can repeat across releases when Build reuses unchanged image
content. `ge-release.sh` still attempts the explicit `api` and `web` swaps on each
apply. Workers use ordinary Compose reconciliation: a repeated digest and unchanged
resolved config need no worker recreation. Since 2026-11-02, `api` and `web` are
replaced without a gap. Both listen with `SO_REUSEPORT`: the API through `ge_api.serve`, which binds only after the app has loaded
and its routes and agent classes are built ("The API's early builds" below),
and the web through the image's `reuse-port.cjs` preload, which also attaches `SIGTERM`/`SIGINT`
handlers once per HTTP server at `listen` time so idle, 0-byte, partial-header, and upgraded
sockets are destroyed at once and each socket's active (including pipelined) responses drain
before closing via `destroySoon()`. `ge-release.sh` starts the new
container beside the old one (`compose up --no-deps --no-recreate --scale <svc>=2`), waits until
it logs a line its server writes only once the socket listens (`Uvicorn running on` from the API,
Next's `Ready in` from the web's listening handler), read once through `docker logs --follow`, which
ends if the container exits. It then checks, in one `ss -Hltnp` read, that one of the new container's
processes (`docker top`) listens on the port, and only then stops and removes the old one. Plain
uvicorn, which a rollback image runs, writes that line only after it binds and exits first when the
old api holds the port; `ge_api.serve` binds its shared socket itself, so uvicorn skips the line,
and `_GracefulServer.startup` writes it once the socket listens (2026-12-22, PR 4210). An image
built between 2026-11-02 and that change runs a `ge_api.serve` that never writes the line, so a
rollback to one waits out `GE_HEALTH_TIMEOUT_SECONDS` (120 s), removes the new api, and the plain
`compose up` recreates it, with an API gap as before the swap existed. Until 2026-12-17 it polled
`ss` for a second listener. A lone container can pass the final HTTP check after a failed
probe without logging a running line. Multiple containers must each log readiness first. The compose
file gives `api` (`uvicorn`) the workers' `stop_grace_period: 150s` for open requests (2026-12-16
23:52:39 UTC, `ge-api-1714`). Web keeps Docker's 10 s default: `reuse-port.cjs` closes idle,
0-byte, partial-header, upgraded, and post-response keep-alive sockets on `SIGTERM` (after `ge-web-1722`
was force-killed at 2026-12-17 01:53:22 UTC and `ge-web-1724` at 05:36:49 UTC, while interim
`ge-web-1723` stopped in 0.11 s at 05:34:22 UTC; the production cause remains unconfirmed because
no per-socket trace was captured, and why `ge-web-1723` exited in 0.11 s while the other two hung
remains open outside local reproduction). `reuse-port.cjs` now logs `ge-web sigterm idle=<n>
active=<n> upgraded=<n> handles=<Type:n>` (appending `active_oldest_ms=<n> active_path=<path>` with
query strings stripped and non-static identifier/token path segments normalized to `:id` when an
active response is tracked) at shutdown (`SIGTERM`/`SIGINT`) and `ge-web sigterm closed ms=<n>`
when the server closes, so the next release's journal shows which class and route held the old
web. Destroying
partial-header sockets drops mid-send
requests whose headers have not finished and requests taking over 10 s still hit Docker's stop timeout.
Docker sets that grace when it creates the container, so it takes effect from the release
after the one that ships it. Each release raises
the container number (`ge-api-2`, then `ge-api-3`). If the new container does not log that line
within `GE_HEALTH_TIMEOUT_SECONDS`, the release removes it and the plain `compose up` recreates the
service as before. That fallback also runs once, the first time the old container predates port
sharing. Compose does not travel with the image, so the `api` command checks for
`ge_api.serve` and starts plain `uvicorn ge_api.main:app` on an image built before it (a
rollback); that api does not share its port, so its next release takes the fallback once.
Two running containers of one service (an earlier swap cut short) also skip the swap. Before this change, compose stopped the old `api` and `web` and started nothing until
the worker drain ended, and the API then spent ~53 s importing: in the 2026-11-03 01:47 UTC
release, web was down 34 s and the API 84 s. The worker containers are not swapped.
When Compose recreates them, they stop and then start, and Temporal holds their work meanwhile.
The compose file gives the three Temporal worker containers
(`worker`, `score-worker`, `finish-worker`) `stop_grace_period: 150s`, the worker's 120 s activity
drain plus its shutdown, so a step in flight can finish instead of being killed at Docker's 10 s
default (2026-11-02). A stage cut anyway retries: `plugin_run_stage` has no attempt cap
([temporal-orchestration](../architectures/temporal-orchestration.md)).

**The API's early builds** (2026-12-24, STA-1573, [ADR-0060](../adrs/adr-0060-api-startup-gc-freeze.md)).
Before it takes its port, a new `api` container logs one line for each of two builds:
`early build step=routes built=<n> seconds=<s>` and `early build step=agents built=<n> seconds=<s>`.
`early build failed step=<name>` stops nothing: the first request builds that part instead. An
agent class that cannot be imported gives no such line: it keeps its row, with its error, and counts
in `built`.
They use up part of the 120 s. The slowest of 389 API starts from 2026-12-11 to 2026-12-24 took
57 s from container to serving (median 25 s); with the builds about 90 s is expected for such a
start and 37 s for a normal one, both estimates. Past 120 s the release recreates the container,
as above, and the API is away for one whole start. **The way back:** if the first release's two
lines add up to more than 25 s, or a start takes over 90 s, take the `agents` build out of
`_build_early` in `ge_api/serve.py` and keep `routes`. Put the measured seconds here in place of
the estimates.

Once `healthy_within` passes and before reporting `healthy` (and before `docker image prune -af`),
`ge-release.sh` runs one non-gating catalog publication step in the unique running `api` container
of the selected `control_plane` image within one shared `HEALTH_TIMEOUT` budget (STA-470,
[ADR-0027](../adrs/adr-0027-harness-catalog-through-zero.md)). When `HEALTH_TIMEOUT` is zero or
otherwise not a positive integer, the step skips with a warning rather than running unbounded or
failing deployment. Otherwise, a host-side process-group deadline (`timeout --signal=KILL
"${HEALTH_TIMEOUT}s"`, omitting `--foreground` so any Docker plugin or child holding stdout/stderr is
killed together) bounds both container selection (`docker ps -q` filtered by `status=running`,
`label=com.docker.compose.project=ge`, `label=com.docker.compose.service=api`,
`label=com.docker.compose.oneoff=False`, and `ancestor=<selected image>`) and `docker exec` by
container ID — never bare `compose exec` or a guessed slot, creating no extra container, adding no
privilege, and sharing the live `api` container's `/run/ge` tmpfs and `65532:65532` user. If zero or
multiple running containers match, it warns and skips without invoking a wrong image. A shared
integer-second expiry (`date +%s` + `HEALTH_TIMEOUT`, 1-second granularity) is passed into the target
container's `sh -c`: zero or negative remaining time exits `124` before launching Python (preventing
delayed stale writes), remaining time is capped at `HEALTH_TIMEOUT`, and `exec timeout --foreground
--signal=KILL "${left}s" python -m ge_api.services.harness_catalog` bounds lock waits, stalled
queries, and stuck worker threads under that same budget (no arbitrary new duration, second cleanup
budget, polling, detached writers, or deployment gate; this bounds the publication step and cannot
guarantee recovery of the entire watcher from a globally dead Docker daemon). Because updated API
processes cannot publish at startup and arm no background retry, only this release step writes
`harness_catalog` (while `healthy_within` itself checks running services and restart deltas, and
`swap` warns if stopping an old container fails), and intentional rollbacks naturally publish the
rolled-back image's catalog. Because `docker exec` writes to its client rather than Docker's `gcplogs`
driver, its stdout/stderr reach `ge-release.service` (systemd journal / stderr) rather than `gcplogs`.
With Zero enabled, it rewrites only rows whose digest moved and emits
`harness catalog: <N> entries, <W> written, <R> removed` at `INFO` through
`ge_core.process_logging.info_line` even under the API's `WARNING` root; on degraded Harbor discovery
it warns and skips the table entirely, and on a database or runtime error its transaction rolls back
and the CLI warns with the exception class only (and guards `dispose_engine()` the same way) while
`ge-release.sh` still reports the release `healthy` (no gate or retry timer). If `SIGKILL` terminates
the publisher after commit and before exit, the committed rows stand and the outcome is unknown to
the watcher. On an older image carrying the prior startup writer without the CLI entrypoint,
`python -m` exits 0 as a no-op while that image's own startup writer runs; on an image predating the
module, the step logs its non-gating warning and still reports `healthy`.

## 1. Apply the VM

`main_vm_enabled = true` is already set in `infra/control-plane/dev/dev.auto.tfvars`; run
`mise run control-plane:tf:plan`, review it, and apply the saved plan. From a bare project, the plan adds
the instance, its scratch disk, the empty secrets and the grants below, the release
bucket, the deployer account and its workload identity pool, and the Cloud SQL memory, CPU and lock-wait alerts (see Alerts below). The
first boot stops at the first secret with no version; step 3 reruns it.

The CAS bucket's `gePocCasRuntime` role predates Terraform and grants no delete. Since
2026-10-10 `cas_staging_delete` gives the runtime account, `ge-poc-storage` and each contributor
account from `developers.tf` `roles/storage.objectUser` on that bucket under an IAM condition limited to `staging/`, so
streamed uploads can delete their staging copy. The `ge-poc-storage` binding stays with the
VM switched off, since the laptop uploads either way. It was applied with a plan targeted
at that resource alone (2 added, 0 changed, 0 destroyed).

`main_vm_plugin_run_cleanup` grants the API runtime and each contributor account from
`developers.tf` delete-only access under CAS `plugin-runs/`. Apply this binding before using analysis deletion on the VM.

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
  For [ranked search](../architectures/catalog-search-index.md#ranked-http-search),
  put `GE_API_SEARCH_CURSOR_SIGNING_SECRET` in the control-plane env file.
  In a build that takes payments, Stripe Checkout reads `GE_API_STRIPE_SECRET_KEY`,
  `GE_API_STRIPE_WEBHOOK_SECRET`, optional `GE_API_STRIPE_PUBLISHABLE_KEY` and
  `GE_API_WEB_ORIGIN` from the control-plane env file. In that build, the API returns
  `GE_API_STRIPE_PUBLISHABLE_KEY` in the checkout response for Stripe Payment Element, so it
  lives in `control-plane.env` rather than `web.env`; omitting it keeps the hosted Checkout
  redirect. It is a public key, so compose does not mask it in workers. This repository's
  settings have none of these Stripe values since STA-1061 slice 1.17 and ignore them.
  Compose overrides `GE_API_STRIPE_SECRET_KEY` and `GE_API_STRIPE_WEBHOOK_SECRET` with empty
  values in the workers. Use a restricted Stripe key
  with Customers and Checkout Sessions write access (including Session reads)
  and read access to list Refunds. Verify those permissions in Stripe test mode.
  Register the public `/api/stripe/webhook` endpoint (served by a web build that takes payments;
  this repository has no web relay since STA-1061 slice 1.1 and no Checkout or webhook route since slice 1.5) for `checkout.session.completed`,
  `checkout.session.async_payment_succeeded`, `checkout.session.expired`,
  `charge.refunded`, `refund.updated`, `refund.failed` and
  `charge.dispute.funds_withdrawn`. Checkout answers
  503 when its API key or return origin is missing, and the signed endpoint answers
  404 when its signing secret is missing.
  In a build that registers [Stripe usage delivery](../adrs/adr-0047-stripe-usage-meter-delivery.md),
  `GE_WORKER_STRIPE_METER_SECRET_KEY` and `GE_WORKER_STRIPE_METER_EVENT_NAME` in the
  control-plane env file turn it on, and it stays off until both are set. This repository's worker
  has no delivery since STA-1061 slice 1.5 and neither setting since slice 1.17. For that build, use
  a separate restricted key with Customers and Billing Meter Events write access in the same Stripe account and mode as
  Checkout. Compose masks it in the API, score and finish workers. Configure
  the meter to sum integer USD cents from `value` for the customer in
  `stripe_customer_id`. Enroll a billable organization with a future `stripe_usage_from`
  after the key and meter are ready. Attempts must also meet `charges_from`.
  The worker logs permanent failures with their ledger entry ID. Read
  `stripe_usage_deliveries` for that ID to see the outcome and retry deadline.
  `GE_WORKER_RESEND_API_KEY` and `GE_WORKER_BILLING_EMAIL_FROM` (the From address) in the same file
  are for a build that sends billing email; this repository's settings have neither. Use a Resend
  key limited to sending. Compose masks the key in the API, score and finish workers.
  The five `GE_API_GITHUB_APP_*` rows are the laptop's values: one App serves every origin
  whose callback it registers (`okf/architectures/repo-sources.md`). They first reached
  production as version 13 on 2026-10-11; before that, prod's GitHub routes answered 503.
  The five `GE_API_REVIEW_RUNNERS_*` rows belong to a second App, `standardenvs-review-runners`,
  which starts a Batch VM for each queued review job (`okf/architectures/review-runners.md`).
  With any of the five unset, `/api/github/review-runners` answers 404 and no VM starts.
- Deployment switches: the control-plane env carries every row of
  `packages/ge-core/src/ge_core/deployment_switches.py` that is `required` or `prod-only`,
  at the value `env.example` shows, except `GE_WORKER_SERVES` and
  `GE_WORKER_BUILD_EVENTS_RECOVERY_TOPIC`, which `compose.yaml` sets.
  `test_deployment_switches.py` fails when the template drifts. The
  snippet below adds only the four rows the 2026-10-02 secret lacked; any other row in `env.example`
  must already be in it. To add them to an existing version with the values held only in shell
  variables (bash, from the laptop checkout root; `P=general-envs-poc-20260824`):

  ```
  old="$(gcloud secrets versions access latest --secret=ge-main-control-plane-env --project=$P)"
  new="$(printf '%s\n' "$old" | grep -vE '^(GE_HARNESS_VERSIONS_ENABLED|GE_CLI_MODEL_LISTING_ENABLED|GE_AWSBATCH|GE_EC2__[A-Z_]+|GE_RUNNER__ALLOWED_LANES|GE_WORKER_MAX_LAUNCHES_PER_TICK)='
         printf '%s\n' 'GE_HARNESS_VERSIONS_ENABLED=true' 'GE_CLI_MODEL_LISTING_ENABLED=true' 'GE_RUNNER__ALLOWED_LANES=["gcpbatch"]' 'GE_WORKER_MAX_LAUNCHES_PER_TICK=50')"
  old_names="$(printf '%s\n' "$old" | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | sort)"
  new_names="$(printf '%s\n' "$new" | sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' | sort)"
  printf '%s\n' "$new_names" | grep -vxF "$old_names"   # names added
  printf '%s\n' "$old_names" | grep -vxF "$new_names"   # names removed: only retired GE_EC2__* or GE_AWSBATCH names, else stop
  printf '%s\n' "$new" | gcloud secrets versions add ge-main-control-plane-env --project=$P --data-file=-
  unset old new
  ```
- The VM runs no trial. The EC2 lane (2026-10-02 to 2026-10-05) ran Harbor in this VM's
  worker and drove each trial's AWS VM over SSH. It is retired
  ([tombstone](../architectures/aws-ec2-lane.md)). Three things left with it:
  `openssh-client` in the image (re-added to `IMAGES["runtime"].apt_packages` in
  `scripts/build_hosted_image.py` on 2026-12-27), the four `GE_EC2__*` values, and the
  token-creator grant on `ge-registry-puller`. The grep above drops a stale `GE_EC2__` or
  `GE_AWSBATCH` line.
  When a lane leaves `RunnerEnvironment`, write the secret without it and rerun the boot
  script before a release carries the change: the new image refuses a lane value it does not know and
  will not start.
- The image still gives its runtime uid 65532 a passwd entry (`ge`, home `/home/ge`),
  because Harbor expands `~` on import.
- The retired AWS Batch lane's `ge-main-awsbatch-credentials` secret and its `/etc/ge/aws`
  mount went on 2026-10-02.
- `ge-main-cloudflared-token`: the token of the remotely managed tunnel `ge-main`
  (`13a52107-ddab-4ba1-9558-5614f6f7e2e5`), from Zero Trust → Networks → Tunnels. Its
  web route, `dev.standardenvs.com` → `http://127.0.0.1:3000`, lives in Cloudflare, not on
  the VM, beside the Zero pilot's `zero-dev.standardenvs.com`; any other hostname gets 404.
  The main domain is not a tunnel route: it is the public-site Worker `se-landing`
  (`landing/`, which replaced `ge-coming-soon` on 2026-11-04), which `deploy-landing.yml` checks,
  builds with Astro into `landing/dist/` and deploys on owner merges touching `landing/**`
  or the shared public-docs and consent inputs listed in `deploy-landing.yml`
  (by hand from `landing/`: `corepack pnpm install --frozen-lockfile`, `corepack pnpm build`,
  then `corepack pnpm exec wrangler deploy`), and which claims `standardenvs.com` as its
  custom domain. It serves the landing page (the 6-card feature showcase, bespoke environments
  band and folded early-access form that posts to the contact endpoint, no signup), `/about/`, the blog under `/blog/` once a post is published,
  `/benchmarks/` (the listed benchmark, read over a signed-out socket to `ZERO_ORIGIN`, a
  `wrangler.jsonc` var, and stored in IndexedDB (`okf/architectures/zero-display-sync.md`, Signed-out reads); its Analysis See more Ranked and By task tiles switch among Input, Output, Cached and Reasoning tokens and Cost, and every See more tile follows the term picked in Analysis; every tile but By task follows the half rule ("Rules that hide" in `okf/architectures/analyze-board.md`)), `/contact/`, `/security-policy/` and `/terms/` (the terms of service; its contact address is the Worker's `CONTACT_TO`, read through `landing/src/lib/brand.ts`), and `/privacy/` (the service records requests, responses, evaluation runs and outputs; model-provider requests are user-routed, except that an administrator can analyze any run they can read, including another member's, with their own provider key; a saved provider key is received and kept in the secret store, with only its reference in Postgres, and the gateway resolves it to call that provider; only evaluation files from the specified repository folder, the settings its manifest gives the import, and the repository's name and commit are retained; the policy says recording is on by default and lists what a gateway record holds, that records deleted after 30 days or on request stay restorable for seven days, what the usage logs and blog comments keep (every API request is logged, with the caller's account identifier when authenticated; a comment-limit hash covers ten minutes and is removed in batches as later comments are posted, so it can stay stored longer, and the same visitor's later comment renews it in place), that a switched-off gateway record stops from the first call after the gateway has the change, and that gateway call records and usage logs are kept for 30 days while no retention period has been set for other information; `landing/tests/privacy-policy.test.mjs` fails when the comment window, log retention, recording default, kept user-agent header, request-log caller id, analysis over another member's run, manifest settings an import keeps or folder-only listing in code stops matching the page). The Terms page links to `/privacy/` as an inline text link. Every page renders the same footer, `landing/src/components/SiteFooter.astro`: its link registry lists Blog (only once a post is public), About, Contact, Security, Terms and Privacy as plain text links, as are the header nav's links (the header's Get early access is the one button in that nav). A test fails if any other source renders a `<footer>`. Another fails if the built footer names Harbor anywhere in its text or attributes, a third if any built style shows Harbor in it as generated content, such as `footer::after { content: "Harbor" }`, and a fourth if any built style, in any link state or theme, gives a footer link a button's box or a button's colors. A box is a background, background-color, background-image, padding, border or border-style declaration, unless every part of its value is a zero length, none, `transparent` or a zero-alpha color, or it is a border shorthand with zero width, a none or hidden style, or no line style that a `var()`, `inherit` or `revert` could still supply; a border's width or color, or a background's position or size, draws nothing by itself and passes, even when it reads a `--button` variable. Only `content`, `quotes`, `list-style` and `list-style-type` show text, so only they are read for Harbor and none of them draws a box, even through a `--button` variable; a font named Harbor passes. The Harbor check reads the text a value can show: it joins split strings like `"Har" "bor"`, decodes each string's CSS escapes before joining, so `\48 arbor` and `"\48" "arbor"` both show Harbor, drops a `\` before a newline inside a string as CSS does, so `"Har\` on one line and `bor"` on the next show Harbor, keeps a comment marker or a `var(` inside a string as text, so `"var(--harbor)"` fails as written, and replaces each `var()` outside strings with every value the styles set for that property and with its fallback, so `var(--front) "bor"` with `--front: "Har"` fails, as does `"Har" var(--none,) "bor"`. Both style checks follow custom properties: a value also counts when it reads a custom property that names Harbor or a `--button` variable through any chain of custom properties, wherever the styles set it, so `color: var(--footer-link)` with `--footer-link: var(--button-text)` fails. Both also read every element's `style` attribute as a rule aimed at that element, and the custom properties it sets join the page's. Both read a selector's `::before`, `::after` and `::marker` as the element it is on, so `nav::marker { content: "Harbor" }` fails. Both read a name as CSS does, decoding escapes outside strings and keeping non-ASCII letters, so `var(--br\61 nd)` reads `--brand` and `var(--brånd)` reads `--brånd`. The two style checks run on the built site in `landing/tests/landing-build.test.mjs`; the scanner they share is `landing/tests/footer-style.mjs`, and its table tests, which need no build, are `landing/tests/footer-style.test.mjs`. The scanner reads CSS as the tokens CSS Syntax defines, through the `@csstools/css-tokenizer` devDependency, so an escaped or uppercase call such as `ur\6c(x{y)` or `COUNTER(n)` reads as the call CSS sees. Those tests list each CSS form the checks read. The same table tests read the header nav in `landing/src/components/Header.astro` with its own attributes, found by its one call to action, the only link to `/#access` (the test fails unless exactly one exists, and exempts it by that destination, not its label; the destination may be bare, in single or double quotes, or in braces as a single, double or backtick string, and must be a whole `href` attribute name, in any case: the scan reads each quoted or braced attribute value whole, however deeply its braces nest, so `data-href="/#access"`, `title="href='/#access'"` and `{"/#access" + "-other"}` are not the call to action). They fail if any other nav link carries `button` as a whole class name, quoted in single or double quotes or unquoted, or has a `class` or `class:list` value that is not only string literals, or a spread attribute, since the scanner cannot read what a computed `class={classesFor(link)}` or `class:list={classMap}` gives, so `not-button` and `button-outline` do not count. The scanner reads HTML numeric character references in a quoted or unquoted class value (`but&#116;on`, with or without the `;`, as browsers do), and JavaScript escapes (`\x74`, `\u{74}`, and `\u` with four hex digits) and backslash line continuations in an expression's string literals (a backslash before LF, CR, CRLF, U+2028 or U+2029 joins the line), as the characters they name, read left to right in one pass, so an escaped backslash (`\\`) is one backslash and `"\\u0062"` stays text rather than reading as `b`; a backslash before any other ordinary character is that character (`"butt\on"` reads `button`), and `\t`, `\n`, `\r`, `\v`, `\f`, `\b` and `\0` read as their control characters. A class value that still holds a `&` after decoding counts as the button class, since the scanner cannot read a named reference such as `&amp;`. A spread attribute (`{...props}`) counts as the button class, on the link or any element inside it; a `{...` inside a quoted value is text and does not count, and a quote inside braces is a JavaScript string, so a spread after `{'="'}` still counts. Attribute names match in any case, so `CLASS` and `HREF` count, and a custom element such as `<a-icon>` is not a link. Comments (`{/* */}` and `<!-- -->`) are taken out before links are read, one tag or braced expression at a time. A `<!--` inside a quoted attribute or a braced string, such as `{'<!--'}`, is text, so it does not hide the links after it; a `</a>` inside a braced string, such as `{'</a>'}`, is text too. A backslash-escaped quote inside a braced string does not end the string early, so `title={"say \" > here"}` and `{'don\'t'}` are read as written. A `<` not followed by a letter or `/` is text too. `</a >` with a space before its `>` closes its link. A link nested in another closes at its own `</a>`, matched by depth. Only the call to action's own tags are removed, so a link nested in it is still read. A link whose opening or closing tag cannot be read fails the test rather than being skipped, so no link goes unchecked. They also fail if any nav link gives a button's box or colors through any style, the stylesheets and the component's own `<style>` block included. The style check's fixture is `Base.astro`'s page frame with the footer and header put at its `<slot />`, inside `div.page`, so a rule such as `.page .header nav a` reaches it, and each `aria-current={…}` expression renders as `aria-current="page"`, the worst case, so a rule such as `.header nav a[aria-current="page"]` reaches every link; the Developer sign in link's `.signIn` divider (`padding-left` and `border-left`) is taken out before the style check, since the scanner reads it as a box. No build check covers the header. Among the CSS forms, the Harbor check reads each counter style a value names, including an anonymous `symbols()` style, and follows a style's `system` only to the style named after `extends`. It also reads each `attr()` from the footer element a rule reaches, and both checks read nested rules and find a rule's braces only outside strings, comments, unquoted `url()` values, calls and `[]`, closing a rule still open where the stylesheet ends as CSS does. A comment keeps the values on each side apart, as CSS reads it, so `background: #fff/**/0` gives a footer link a white box. The header shows the brand mark on its dark tile in both themes; the blog
  features the agent illustration and keeps its RSS feed available without displaying RSS links.
  The CLI reference at `/docs/cli/` is a static public page. Its header omits Developer sign in.
  The landing header and footer link to the app's public `/docs` index, and the CLI reference
  links to `/docs/quickstart`. Set `PUBLIC_GTM_ID` in the GitHub `landing` environment after
  STA-1816 configures manual page views and restricts Tag Manager publishing to the owner.
  Changing or rotating `PUBLIC_GTM_ID` in that environment does not trigger `deploy-landing.yml`,
  so the repository owner must manually dispatch **Deploy landing** on `main` to publish the change.
  An empty value builds without the card, its footer control, or Tag Manager. Canonical pages
  offer the shared 180-day analytics choice, excluding HeadlessChrome and browsers with
  `navigator.webdriver` set to true. On Allow,
  each document sends one query-free page view. The consent card links to the site's
  analytics explanation at `/privacy/#site-analytics`; the footer control changes the choice.
  See [Site analytics](../../landing/README.md#site-analytics) for the behavior after No thanks.
  `/robots.txt` lets
  every crawler read every page and names `/sitemap.xml`, a copy of the sitemap index the build writes; the index
  lists `sitemap-0.xml`, which leaves out blog drafts. `/llms.txt` is generated at build time by `landing/src/pages/llms.txt.ts`
  from `services/api/src/ge_api/docs_public.json` with a short summary, billing, and the optional live benchmark count (ADR-0113). All three are static files, so the Worker does not run for them. The homepage emits `Organization` and `WebSite` JSON-LD, published articles and lab notes emit `BlogPosting` JSON-LD, and drafts and `/404` omit JSON-LD (`landing/src/lib/json-ld.ts`). `landing/public/_headers` serves every file under `/_astro/` (each named with a content hash) with `Cache-Control: public, max-age=31536000, immutable`; pages keep their own headers, and a missing `/_astro/` path's 404 page carries the header too. The Worker's script answers `GET` and `HEAD` on `/404`, `/404/`, and `/404.html` with HTTP 404 using the built 404 page (stripping conditional headers), and answers
  `POST /api/contact`, which verifies Turnstile and sends one email over SMTP through the
  `dave@standardenvs.com` Google mailbox, whose alias `info@` is the sender and inbox
  (an alias cannot sign in; `landing/worker/smtp.ts`), storing nothing, and
  returns 503 until the Worker secrets `TURNSTILE_SECRET` and `SMTP_PASSWORD` are set
  (`landing/README.md`). A 5xx reply from the mail server, such as a rejected login, also
  returns 503 and tells the visitor to email `CONTACT_TO`; a 4xx reply or a dropped connection
  returns 502 with a retry. It also gates `/blog/drafts/`, stamping `X-Robots-Tag: noindex, nofollow` on every response from that route (`landing/worker/drafts.ts`): a draft is served only with a `ge_drafts` cookie holding
  a token the API signed for an admin or dev, checked against the Worker secret
  `BLOG_DRAFT_SECRET`; anyone else is sent to `dev.standardenvs.com/blog/draft-access`
  to sign in. That secret and the API's `GE_API_BLOG_DRAFT_SIGNING_SECRET` hold one value, and
  until both are set drafts answer 503 and comments cannot be posted ("Drafts" in `landing/README.md`). Draft
  reviews and the public comments on published posts make the Worker call the app; the landing's counts
  do not (the Worker reads them, with the date they last moved, from KV, which the API writes: "Counts" in `landing/README.md`), and neither does
  the `/benchmarks/` card list. The Worker writes the cards held in the `site-benchmarks` key into the built page's
  empty `<main>`, except on a `?listing=` results page. The API rewrites that key after each public listing change.
  A missing, empty or malformed value serves the page as built ("Benchmarks catalog" in `landing/README.md`). Reviewer pages and
  saves, the author's review panel and every comment section reach
  `APP_ORIGIN/api/blog/*`, which is `dev.standardenvs.com` through this tunnel. That web
  route is outside the AuthKit sign-in and forwards only the API's `/blog/review*`,
  `/blog/reviews*` and `/blog/comments*` routes, with the caller's token; a new comment needs the
  Worker's own short-lived signature. A built note may use `notes`, `drafts` or `topics` as
  its slug; those names remain reserved as blog-root routes. Comment reads with more than one `post` are refused
  before forwarding; the contact form accepts quoted local parts with valid escapes, and
  rejects malformed quotes, backslashes and address-list punctuation elsewhere in an address.
  Public comments have request-size, posting-rate and
  thread-capacity limits; public and moderation reads page through retained comments
  (limits, legacy compatibility and exceptional oversized rows: "Comments" in `landing/README.md`). While the tunnel or
  the VM is down, the landing page keeps the last counts and "As of" date the API stored, reviewer pages and the panel
  answer 503 and comment sections say comments are unavailable. A draft already unlocked by its `ge_drafts` cookie still opens ("Review
  rounds" and "Comments" in `landing/README.md`). The evaluation/refinement loops article is
  published at `/blog/evaluation-refinement-loops/`; its draft route no longer serves the post. The
  article dates its 258-benchmark figure (Oct 30, 2026) and links the homepage for the current count.
  Post-body links stay inline even if given the button class; actions outside the body keep their button styling.
  Article and chart-data edits reach the public page or live draft, according to the post's
  status, in the next landing deploy. When a draft is shared, the Worker sends that
  build to the app, which stores it as a numbered version in the database. A reviewer's page and
  the files it loads from `<draft>_review/files/` come from the app through this tunnel too, so
  later deploys do not change their copy, and a share the app cannot store answers 503. There is no Cloudflare Access app: WorkOS sign-in is
  the site's one gate, so who may create an account is decided in the WorkOS environment
  whose client the web uses. Until the secret has a version, the boot
  script logs that the tunnel stays down and starts everything else. The old names
  (`general-environments.ai`, `general-environments.com`, `genenvs.ai`,
  `standardenvironments.com`, each with `www.`, and `www.standardenvs.com`) are proxied
  placeholders that a Single Redirect rule per zone sends to `https://standardenvs.com` with a
  301, path and query kept; `dev.general-environments.ai` goes to `dev.standardenvs.com` with
  a 308 so a caller's method survives. Mail records on the old zones stay, since their
  addresses are Workspace aliases.

## 3. Rerun the boot script

```
gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap \
  --command 'sudo google_metadata_script_runner startup'
```

It ends by starting `ge-release.service`, which waits for the first release.

### After a merge that changes the VM's config

The change applies with the next release that carries it, since a merge alone only builds
images (ADR-0028).

`infra/terraform-roots.toml` names every directory of `.tf` files under `infra/`: each root
with the Deploy job that applies it (`terraform` or `gateway`) or why none does, and each
module a root calls (`[[modules]]`). Deploy's `terraform` job applies `infra/control-plane/dev`,
then `infra/gcpbatch`, then `infra/sandboxes` (the sandbox network, in a Google project of its
own; its [README](../../infra/sandboxes/README.md) lists the project and the GitHub secret
it needs before its first apply), then `infra/refinement`. Its `gateway` job applies `infra/litellm/gcp`, the one root the
merge's own registry gives it (`terraform_roots.py deploy --job gateway --one` turns red unless
there is exactly one). That job applies the gateway and runtime facade services, the two catalog sync jobs and the files
they mount, then fails red with `Terraform drift` on whatever a fresh plan of that root still
shows, through the same `terraform_apply_root.sh --check` ([the gateway
runbook](platform-gateway-cloud-run.md) section 1). `infra/gcpbatch/bootstrap` is exempt, as
the one-time root that creates the state bucket on local state.

The `infra/cloud-sql-backups` root (STA-359) is exempt from Deploy: Dave
owns the independent project and state backend and must review and apply
its plan separately. Its tests use a mock provider; no deploy job plans it.

On every release (not a rollback, not while `DEPLOY_PAUSED` is `true`, and not when Deploy's `build` job failed) the `terraform` job:

- fails red when `scripts/terraform_roots.py check` finds a directory of `.tf` files under
  `infra/` that the registry names neither as a root nor as a module, an entry whose path holds
  no `.tf` files, a path the registry names more than once (as two roots, or a root and a
  module), or a root that names both a job and an exemption, neither, or a job other than
  `terraform` or `gateway`. It also fails when the registry gives the `gateway` job other than
  exactly one root, or one outside `infra/litellm/` (`deploy_decide.py`'s `GATEWAY_TREES`), since that
  job applies one root and runs only when that tree changes. It fails too on a file read the
  pre-push selection cannot follow, naming its file and line: a `templatefile` or `file*` call
  in a registered root's `.tf`, `.tf.json` or Terraform test files whose path is not a literal
  `"${path.module}/<path>"` (a `.tf.json` file's escaped quotes never are); any such call
  in a module, whose `path.module` is its own folder; or any `file*` call in a `templatefile`
  template's `${...}`, where no `path.module` anchors the path. A function name in a comment, or in a
  string's or heredoc's literal text, is not a call. The check finds roots and modules from the
  directory listing alone, never from a `.tf` file's contents or a workflow, so a new root or
  module is added to the registry by hand. The pre-push `contracts-terraform` target runs the
  pushed tree's own copy of this check first ([pre-push reviews](pre-push-reviews.md)), and this
  run after the merge stays as the last check;
- skips a merge from before `infra/terraform-roots.toml` existed, since Deploy runs main's
  workflow on that merge's checkout, which lacks the job's scripts, and the registry's own merge
  applies every root after it;
- skips a merge that the newest apply attempt already carries (`last-release.sh terraform-sha`,
  read by `deploy_decide.py superseded`), because each plan covers the whole root and an older
  merge's plan would undo a newer one. The newest attempt counts even when it failed, since it
  may have applied part of its commit, and each attempt is a `terraform-release` Deployment
  whose status is the job's outcome;
- for each root in registry order (`scripts/terraform_apply_root.sh`), plans with the Terraform
  that `mise.toml` pins and beast's own gcloud login, minting a fresh token before the first plan,
  the apply and the second plan, pipes the saved plan's `terraform show -json` into
  `terraform_roots.py check-plan` (an empty plan too, so every release's log shows each root's
  check), applies a non-empty plan the check passed, then plans again and fails red with a
  `Terraform drift` error when changes remain. A failed init, plan, check or apply fails it with
  `Terraform not applied`. The red job fails the Deploy run, which GitHub reports as it does any
  failed stage, and the next release's Deploy plans and applies again.
- `check-plan` refuses, with a `Secret version not kept` error, any managed
  `google_secret_manager_secret_version` the plan deletes (a replace, a destroy or a deposed
  object) while its state holds a `deletion_policy` other than `ABANDON`, because Terraform
  destroys with the policy in state, and `DELETE` or `DISABLE` strands a revision that mounts the
  version (2026-11-30: the gateway's first apply destroyed the config and callback versions its
  serving revision mounted). It also refuses any version the plan leaves on a policy other than
  `ABANDON`, whether the plan creates, updates or keeps it, so a later replace cannot destroy
  it. It refuses a JSON plan format other than 1.x with `Terraform plan not read`, and prints
  only addresses, actions and policy names, never the `secret_data` the plan holds in clear.

**First release with [live workflow storage](../architectures/gcp-control-plane.md#live-workflow-traces) only.**
Check the Terraform log for the three additions from `infra/control-plane/dev/workflow_traces.tf`
(the bucket, custom role and bucket IAM policy) and a clean second plan.
The secret version check does not prevent unrelated updates or destroys.

Before this job no workflow applied the first two roots. On 2026-11-30 a plan of `main` found #2477's
alert filter, #2620's and #2623's Error Reporting grants and #2639's deployer grant never
applied, and #2977's `kernel_boot_images` output missing from state.

Deploy writes the release bucket and, before releasing, installs `ge-compose` and
`ge-release-script` from the applied metadata. Changes to the env secrets, the tunnel or the
startup script still reach the VM only through step 2 below; until then the VM keeps its old
copy and nothing reports the difference. On 2026-11-03 the API had the landing KV token but not
the account and namespace IDs that #1415 added to `compose.yaml`, so it skipped every push and
logged nothing.

1. Deploy's `terraform` job applies `infra/control-plane/dev`; never apply it by hand. To see
   what the next Deploy will apply, plan from the fast-forwarded root `main` with the Terraform
   that `mise.toml` pins (a newer Homebrew build fails `required_version`). A metadata change
   applies in place and does not reboot the VM.

   ```
   set -a; . ./.env; set +a   # the owner's TF_VAR_* identities, from the root .env
   mise exec -- terraform -chdir=infra/control-plane/dev plan -lock=false
   ```

2. Run the VM step for what changed:

   | What changed | VM step | What restarts |
   |---|---|---|
   | `compose.yaml` or `ge-release.sh` | Deploy installs it from metadata on a forward release; rollback dispatch skips it | The installer restarts `ge-release` if either file changed. If both match, it leaves an active agent running and starts an inactive one |
   | A new `ge-main-control-plane-env` version | Rewrite `/etc/ge/control-plane.env` (below) | The agent reapplies the release, including the API and web swaps. Compose recreates workers whose configuration changed |
   | A new `ge-main-web-env` version | Rewrite `/etc/ge/web.env` from it the same way | The agent reapplies the release, including the API and web swaps |
   | `startup.sh`, a `release.conf` value, runner trust, the tunnel token or the `cloudflared` pin | Rerun the boot script (above) | What changed. The rerun also rewrites both env files from their latest secret versions, so a container that loads a changed one is recreated too. `cloudflared` restarts only for a new token, unit or package (including one a failed earlier run wrote), or when it is not running |

   The API and worker read Temporal client pairs only when they start, so rotating the pairs
   ends in a VM restart (temporal-server runbook), not in either step here.
   The installer removes `runtime.previous` after a successful restart; it exists only to
   restore both files if an install fails, and the previous script remains in git.
   On restart, `ge-release` resumes from its saved healthy generation if it is numeric
   and both `release.conf` and `compose.yaml` match the saved copies. Otherwise it starts
   from generation zero. A boot removes the saved record.

Copy the compose file, show its diff, and let `ge-release` apply it:

```
gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap --command 'sudo bash -c "set -e
curl -fsS -H Metadata-Flavor:Google http://metadata.google.internal/computeMetadata/v1/instance/attributes/ge-compose >/opt/ge/compose.yaml.new
diff /opt/ge/compose.yaml /opt/ge/compose.yaml.new || true
mv /opt/ge/compose.yaml.new /opt/ge/compose.yaml
systemctl restart --no-block ge-release"'
```

Rewrite the control-plane env file from the secret's latest version. For the web,
replace `control-plane` with `web` throughout the command. Hold the release lock
while replacing the file, clearing the saved generation and requesting the restart.
The saved record does not track either env file.

```
gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap --command 'sudo bash -c "set -e; umask 077
exec 9>/run/ge-release.lock
flock 9
gcloud secrets versions access latest --secret=ge-main-control-plane-env >/etc/ge/control-plane.env.new
mv /etc/ge/control-plane.env.new /etc/ge/control-plane.env
rm -f /opt/ge/release.healthy/generation
systemctl restart --no-block ge-release"'
```

After an env rotation or a change to Compose, `ge-release` reads the current release, attempts the API and web swaps
described above, and runs `docker compose up -d`. Compose recreates workers only when
their resolved config changed, and an env file is part of the config of every service
that loads it. Check the new containers with
`sudo docker ps --format '{{.Names}} {{.CreatedAt}}'`, and that the tunnel kept running with
`systemctl show cloudflared -p ActiveEnterTimestamp`. On 2026-11-03 #1415's compose change
recreated only `api`, which served again 30 seconds after the restart, and the tunnel kept
running.

Older boot scripts restarted `cloudflared` on every run, and `dev.general-environments.ai`
showed Cloudflare's error 1033 until the tunnel reconnected. A rerun made only to apply an env
change took the site down that way at 01:07 UTC on 2026-11-03.

## 4. Release

A release is the Deploy payload `{commit, control_plane, web, plugin_run, alembic_head}`,
with each image named by digest in this project's registry. Build on beast, runtime
first: `control-plane` and `plugin-run` are built on that version's shared runtime image
as their base; `plugin-run` runs it as root (`images/plugin-run`).

```
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py runtime
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py control-plane
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py web
DOCKER_HOST=ssh://beast uv run python scripts/build_hosted_image.py plugin-run
```

A pushed build leaves only its own tag local: `drop_older_local_copies` removes that
repository's older copies (an untagged one by its ID), and the image a same-tag rebuild
displaced, once the push lands, since the registry keeps every tag. A copy a
container still uses stays. Without it, beast's Docker disk filled with ~965 release copies
on 2026-10-18 and Build images failed in `apt-get`. `--no-push` builds keep every copy.

Both web image builds stage `images/web/register.mjs` alongside `reuse-port.cjs`.
Node runs the compiled [indexing hook](../adrs/adr-0117-app-search-indexing.md)
before `web/server.js` starts listening, so the first request gets the same policy as later ones.

The web image has no Docker Hub base. Its `node` stage starts from this registry's
`ge/python` bookworm-slim image and installs `.nvmrc`'s Node release from nodejs.org;
`images/web/fetch_node.py` refuses the tarball unless its SHA256 matches the row in
`images/web/node-releases.json`. A Node bump edits `.nvmrc` and `web/.npmrc` and adds
that release's `x64` and `arm64` checksums; `test_build_hosted_image_script` fails until
all three agree. Before installing packages, the build stage copies `web/patches`
beside the manifests, where `web/pnpm-workspace.yaml` declares `@xterm/xterm@6.0.0`'s patch
(STA-1177-4; drop it at the first xterm release with upstream xterm.js `e2f45b5f4`).
The runtime stage copies only the `node` binary and creates the `node`
user as uid 1000, which compose's `user:` and `ge-web-egress` key on. The base's
own bundle still trusts the emSign G3 root. The web image installs `ca-certificates`
from bookworm-security. The content tag hashes the resolved bundle and its dependencies.

With `HOSTED_READER_APP_ID` set, Build uses the reader App after admitting the
public tip. The App reads the hosted main SHA and its CI jobs. The latest matching
`ci.yml` push to main qualifies when its current attempt's `merged` job succeeds,
even if the workflow is still dispatching Build. A missing, pending or failed
marker keeps the hosted SHA and check ID from the last successful production
release when it has a pair. If both sources are missing, Build looks for
the newest verified paired Build. A history read failure then stops Build.
If the lookup finds no pair, public changes can proceed alone. With no App
ID, Build uses the public diff alone.

Build compares the selected hosted SHA with the last successful production
release. Until that SHA ships, even a docs-only merge builds again, reusing
unchanged images. This includes the next merge after a failed Migrate.
Beast checks out both full SHAs, verifies the independent
Git roots and revisions, and removes `.hosted/` after the image step. When no
pair is set, the checkout and the verify step read an empty JSON object, so a
skipped step still parses. The optional `pair` field records each repository,
SHA and CI workflow run ID plus the Build run ID and attempt as `release_id`.
When a pair is set, Build passes it to `scripts/build_hosted_image.py` for
`control-plane`, `web` and `zero`. Runtime and plugin-run stay public.
Without a pair every image builds from public HEAD.

The control-plane Dockerfile installs the team-harness wheel that a paired build stages in
`team/`, and adds it to `/opt/ge/runner-code/manifest.json`
(`ge_core.runner_code.add_wheels`). That turns team runs on ([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)).
An unpaired build stages `team/` empty, and its image keeps the runtime's list. A paired
`control-plane` build fails when the private commit has no `scripts/stage_team_harness.py`, or
when that script fails.

A paired Build adds the immutable sidecar digest to this record and fails
if it cannot upload it. Without a pair, a failed upload does not fail Build.
The production `main-vm-release` Deployment records which pair shipped.

When the paired hosted revision contains a `sandbox_image` Git tree,
Build records its SHA as `sandbox_recipe_tree` in `hosted-image-build`.
The `--verified` mode of `scripts/hosted_build_record.py` resolves a Build release
ID against its successful producer and exact attempt. It verifies the archive
digest and the recorded public CI result and hosted `merged` marker before
returning the pair.

Build's cache and fallback lookups read unexpired `hosted-image-build` artifacts
in order of creation, newest first. A no-op Build has no artifact and does not
hide the preceding record. The reader checks the successful main Build producer,
archive digest and run attempt. For paired records it also checks the release ID
and public SHA against the producer. Actions artifact retention applies.
Older attempt-suffixed artifacts cause a rebuild until Build uploads the new format.
Build adds the release tag to a digest only when the content key and registry
digest both match that record. A missing, expired or mismatched record causes a
build. The next record comes from the fresh push or the verified reused digest.

Web hashes its archived files and build URL. Runtime installs `ca-certificates`, `curl`,
and `openssh-client` (`IMAGES["runtime"].apt_packages` in `scripts/build_hosted_image.py`)
and hashes its apt plan alongside its staged execution wheels,
Harbor wheels and locked requirements, including the ge-core extras named by
`services/api`'s `ge-core` dependency so plugin-run keeps the harness packages
control-plane supplied before the split; control-plane hashes its staged application files
including the baked CLIs, runner contract, Python requirements and a paired build's
team-harness wheel, and takes its base
from the same Build job's runtime digest. Pip verifies the artifact hashes exported from
`uv.lock`. Build fetches Git history on Beast so it can check the recorded runner source
is an ancestor and the contract matches. Plugin-run uses the runtime digest from the same
Build job. Its pnpm
installer verifies the tarball against the SHA-512 pin in `web/package.json`,
`images/web/fetch_bun.py` installs `.bun-version` into `/usr/local/bin/{bun,bunx}`
after verifying its SHA-256 against `images/web/bun-releases.json`, and
`uv` pre-installs `.python-version` into `/opt/uv-python`.
The plugin-run content key hashes that locator from the web manifest,
`.python-version`, `.bun-version` (also in `scripts/deploy_decide.py` `DEPLOYABLE`),
the staged Node and Bun installer files, and the plugin definitions it copies to
`/app/packages/plugins`.

The Debian images resolve packages on their pinned amd64 bases and check the
same plan before installing. An unresolved fingerprint builds under the release
tag. A build with a resolved fingerprint pushes its content tag and release tag.
The Debian `--print` preview shows the commit tag. Public-only Deploy reads
the release tag to name the image by digest. A paired Deploy takes the
recorded digests directly. Cleanup uses the release tags and recorded holds.

The web build type-checks test files. Its committed archive and Docker build stage
both include `packages/plugins/run-analysis/tests/fixtures/`, shared with the web
observability tests, `packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json`, and
`packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json`.
An import outside `web/` must be present in both `_stage_web` and the Dockerfile;
`test_staged_paths_exist_and_the_web_dockerfile_copies_only_them` refuses a staged path
that no longer exists, a relative import from `web/src` outside every staged path, or a
Dockerfile copy of an unstaged path, but checkout-level tests alone do not prove that
the image builds. Validate with
`scripts/build_hosted_image.py web --no-push` from the committed change.
Image-build failure prevents the following migration and deployment, so a local
checkout can be ahead of the shared database even while production remains aligned.

The control-plane image carries `okf/research/gateway-smokes.json` in its working
directory `/app`, where the API's registry finds it: without it no harness counts as
gateway-proven and the roster shows most harnesses unavailable. Editing that ledger on
`main` rebuilds and releases the image like a code change. The same directory holds
`sandbox_image/shell.digest`, the pinned sandbox shell image reference a setup image
build reads, and editing it rebuilds and releases the image the same way.

The same `/app` holds `packages/plugins` (2026-10-11), the in-app plugins the API and
worker find through `ge_core.run_plugins.plugins_root()`; the plugin-run image also
copies that tree to `/app/packages/plugins` and sets `GE_PLUGINS_ROOT` to it, so its
build-time Claude plugin install and `plugin_exec.main()` find the plugin definitions;
`GE_PLUGINS_ROOT` in the
process environment overrides it (Settings and `.env` do not). Each plugin ships only its
`plugin.toml` and `src/`; without them Analyze reports no plugin. An external plugin
(2026-11-12, `external = true`) ships its `plugin.toml` alone: the app shows its card and
reads none of its `src/`, and it may have none. `packages/plugins/shared/` (2026-12-02)
ships whole beside them: the components skills bake through `[skill] shared`, without which
Task QA and Analyze fail to load. A plugin's skill, scripts, shared component
or manifest is image content, so changing one releases the image.

`/app` also holds `services/api/migrations` (2026-11-07), whose scripts name the schema
head `ge_worker.schema_gate` compares with `alembic_version`; without them
`alembic_head()` raises and the worker does not start.

The Cloud Run job `ge-plugin-run` (`infra/control-plane/dev/plugin_run.tf`) runs each
plugin analysis on the `plugin-run` image. Terraform creates it and ignores its template,
because provider 7.33.0 has no sandbox launcher field: Deploy's apply reads the job's name
and region from the VM's metadata (`ge-plugin-run-job`, `ge-plugin-run-region`) and runs
`gcloud beta run jobs update <job> --region <region> --image <plugin_run> --sandbox-launcher`
after the VM release, and skips it for a rollback payload with no `plugin_run`. That update resolves the
image as the deployer, so the deployer reads the `ge` repository (`deployer_reads_images`).
The worker gets
`GE_WORKER_PLUGIN_RUN_PROJECT` and `GE_WORKER_PLUGIN_RUN_SERVICE_ACCOUNT` from Terraform, never
the env secret: `main_vm.tf` puts the job's account, name and region in VM metadata,
`startup.sh` writes them and the project into `release.conf`, and `ge-release.sh` carries
them into `deploy.env`, which compose hands to the worker (`GE_WORKER_PLUGIN_RUN_JOB` and
`_REGION` too). An empty job or region keeps the worker's default.

A plugin whose manifest says `lane = "gcpbatch"` (alert triage, 2026-11-11) runs as a GCP Batch job
on the same image, which the worker reads from the Cloud Run job's template, so a release needs no
new step. Its VM starts on the trial lane's own `GE_GCPBATCH__MACHINE_TYPE` and
`GE_GCPBATCH__BOOT_DISK_GB`; a manifest `[resources]` table (`cpus`, `memory_mb`) picks that family's
cheapest type holding the need, with the same `sized_for` a task's declaration uses (which may be
smaller than the lane's type), and a need the family cannot hold is refused. The loader refuses
`[resources]` on the `cloud-run` lane, whose job keeps its template's size. Each role runs in its own `docker run` container. (Until review round 2 of PR 1773 it had
its own fixed `e2-standard-8` row; the principal pointed out the lanes size dynamically.) Batch publishes the job's end to `ge-plugin-batch-events`
(`GE_WORKER_PLUGIN_BATCH_EVENTS_TOPIC`), and the worker pulls
`GE_WORKER_PLUGIN_BATCH_EVENTS_SUBSCRIPTION` (`infra/control-plane/dev/plugin_batch.tf`; both values are
in `infra/main-vm/env.example` and go in the env secret).

`GE_WORKER_REFINEMENT_EVENTS_SUBSCRIPTION` names the subscription with Batch's messages about
refinement jobs ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)). It is empty by default.
Add the line to the env secret once the subscription exists and the worker's Batch account may
read it; until then the worker's reconcile finds each job's end within its interval.

It also carries `codex` and `agy` in `/usr/local/bin`, root-owned so they never
self-update, each at its newest release when the image was built, and `cursor`
from the digest-pinned package in `pinned_clis.toml` because its channel
names a version and no digest. `build_hosted_image.py`
resolves those releases from npm and GitHub (`ge_core/baked_clis.py`, the harness
release catalog's newest-live rule) into `baked_clis.toml`, and the image installs,
digest-checks and version-checks them in their own layer above the wheels, which is
reused until a CLI releases; nothing triggers a build, so a release is baked at the
next image build ([ADR-0012](../adrs/adr-0012-user-model-lists-on-main-vm.md)). Every
artifact download sends the client name `pinned-cli-fetch/1.0` (`pinned_clis.USER_AGENT`),
because `downloads.cursor.com` answers HTTP 403 to Python's default client name (measured
2026-11-17). The verifier image's `install_judge_clis.py`, `images/web/fetch_node.py`,
`images/web/fetch_bun.py`, and
the generated `install_agy.py` (`packages/plugins/code-review/generator/generate.py`)
send the same name, and `test_pinned_clis.py`, `test_build_hosted_image_script.py` and
`test_generator.py` keep them equal. The
worker's `cli-model-listing` sweep, on while `GE_CLI_MODEL_LISTING_ENABLED=true`
(a production-only switch), lists users' models with these baked CLIs in a fresh
home per call under `/run/ge`, removed when the call returns; it installs nothing.

Then set it by hand (the Deploy workflow calls the same script):

```
GE_RELEASE='{"commit":"<sha>","control_plane":"<ref@sha256>","web":"<ref@sha256>","alembic_head":"<rev>"}' \
  mise run main-vm:release
```

This releases the VM only: `ge-plugin-run` keeps its image. A hand release that
changes code the job runs also points the job at the matching image, as Deploy does:
`gcloud beta run jobs update <job> --region <region> --image <plugin_run@sha256>
--sandbox-launcher`, with the job and region from the VM's metadata. A hand release that
moves forward runs `mise run zero:release` first, with the same `GE_RELEASE` (which then
needs its `zero` digest), and waits for the Zero VM's journal to say `ge-zero-release: running
<image> attempt <id>` for the attempt it printed (`sudo journalctl -u ge-zero-release` over the same
IAP SSH), because zero-cache refuses a client newer than itself and the task waits on no report. A hand rollback runs it after the VM, and
skips it when the release names no Zero image: the task then stops with an error and the
Zero VM keeps its image, as Deploy's own rollback leaves it.

For STA-112, merge the 1.12 web and cache release first. In its Deploy logs, verify
that Zero's new digest was running before the main VM released, then verify live
sync in a signed-in session. The separate landing PR can merge after those checks.
After the landing merge, open its `Deploy landing` run and match the run to the
merge commit. Verify the Wrangler deploy step succeeded, then open the public
Benchmarks list and a benchmark detail page and confirm both sync with Zero.
Zero 1.12 served a 1.11.5 landing client in the rehearsal. Before rolling the cache
back to 1.11.5 after both PRs ship, restore the 1.11.5 landing build and roll back
the main VM. Zero resets client groups that used 1.12 aggregates, `groupBy`, `distinct`
or JSON path filters when the cache goes back to 1.11.5, discarding their unsent
mutations. The web and landing Zero clients use read-only queries and send writes
through the API. [Zero 1.12 release notes](https://zero.rocicorp.dev/docs/release-notes/1.12#breaking-changes)

On exit `set-release.sh` removes its private response and token files from `~/.cache/ge-ops/`.
The next run removes files with a dead owner PID or older than a day. A write to `release.json`
between the generation read and the upload makes Cloud Storage reject the upload with HTTP 412.
Manual releases bypass Deploy's queue. A later write can supersede either VM's release
before its agent reads it, leaving Deploy waiting for a report until timeout.

`GE_RELEASE_TIMEOUT_SECONDS` defaults to 900 s, raised from 600 s after STA-1345
on 2026-12-22. The VM shell parses it in the SSH command, so the script exits 2
before making any calls if the value is not a positive whole number of seconds.
Deploy (`GE_RELEASE_READER=deployer`) looks up the `ge-release-reports` subscription
in instance metadata before stopping the agent or writing the object.

The script uses IAP SSH as the caller (beast's login in Deploy) to run
`sudo flock -w <deadline> -E 75 /run/ge-release.lock systemctl stop ge-release`.
Each SSH call sets a 30 s connect timeout and allows four unanswered keepalives
at 15 s intervals. If a pass holds the lock until the deadline, flock exits 75.
The script warns, writes anyway and skips the restart. Other stop errors also
warn and allow the write, but the script still tries to restart the agent.

Each storage request has a 30 s deadline. After a successful write the script tries
to restart the agent unless the stop timed out on the lock. If the write or restart
fails with a restart pending, the exit trap tries the restart once. The start
pass reads `release.json` even if a container sharing the VM account took the
bucket notification. Each lock wait and the report wait has its own deadline,
so a run can take several times the configured timeout.

A hand release prints the generation it wrote and leaves the report for Deploy,
the subscriber. Check the outcome with `gcloud compute ssh ge-dev-main --zone
us-east1-b --tunnel-through-iap --command 'sudo journalctl -u ge-release -n 50'`.
Deploy uses `scripts/release_report_wait.py` to print the report matching the write's
`generation`. A broken stream or timeout before a match fails the wait, even if a report arrives during shutdown.

- `<commit> healthy`: the API's `/health/ready` (Postgres and object storage) and the
  web's `/health` answered `"status":"ok"`. Every Compose service was running on both
  sides of the 30 s settle window. The container names, restart counts and states matched
  the snapshot taken after `compose up`. The watcher then prunes unused images from the
  20 GB boot disk. A rollback pulls by digest.
- `<commit> failed:<service>` names `pull`, `up`, `config`, `compose` or the affected service.
  A failed Docker query for either snapshot reports `failed:compose`. Check for a stopped
  worker even when the HTTP checks succeeded.
  Check the schema before using `/opt/ge/deploy.env.previous` for a manual
  rollback. A public-only worker cannot poll after hosted migrations apply.
  Before changing the commit, control-plane digest or web digest, the
  watcher saves `deploy.env` there if those three
  values match `/opt/ge/release.applied`. A successful `compose up` records that release
  before health checks. A failed pull or up cannot supply the next rollback target.
  Retrying the same build or changing boot settings alone preserves the backup.
- `<commit> refused:<reason>`: the payload named a tag, a repository other than `control-plane`
  or `web` in this project's registry, or no commit sha; nothing ran.
- `<commit> failed:config`: the boot-time `release.conf` or compose file is missing; rerun the boot script.

Every write is a new generation, so setting a failed release again runs it again.

`GE_RELEASE=none` stops the stack (`compose down`) and reports `none stopped`.

### Automatic builds and releases

An eligible merge runs CI and Build images and stops; production moves every hour, when
the scheduled Migrate database run ships what `main` has built since the last successful
release, or at once when a GitHub release is published (ADR-0028), which starts Release,
Migrate database and Deploy in turn. Migrate database and Deploy follow either start, and a
tick that finds nothing new opens no Deployment.

| Workflow | When | What it does |
|---|---|---|
| Build images | CI's successful `merged` marker for the current commit on `main`, or a no-input dispatch on `main` | admits the commit on a hosted runner, supersedes older waiting Build runs, then on `beast`, builds or reuses each image by its own inputs and labels the digest with `sha-<commit>` when the release has deployable changes. It also builds and pushes the immutable `harbor-egress-sidecar:sha-<commit>` from the pinned Harbor. Paired builds also attempt `sandbox-gateway` into its own `sandbox-gateway` registry and record optional `sandbox_gateway` in `hosted-image-build.json`; a failure only warns so the app's images proceed. A Zero build failure emits a warning |
| Release healer | On `main`, a successful CI push by actor `130847618` or a Build images completion from this repository by that actor or the configured `vars.RELEASE_TRIGGER_ACTOR_ID`, excluding Build conclusions `success` and `skipped` | Replaces the pending deadline on beast with a one-shot start of `ge-release-healer.service` after `20m5s` (STA-1135) |
| Release | a published GitHub release | names the tag's commit in its run title (`Release <tag> <sha>`) and nothing else |
| Migrate database | every hour on a schedule (`23 * * * *` UTC), after Release succeeds, or `gh workflow run migrate-database.yml` | A release requires a commit on `main` with a successful build, or a skipped build when no new images are needed; a tick takes the newest commit since the last release that has one. A dispatch skips preflight. `DEPLOY_PAUSED` skips a tick or release while a dispatch runs through to the paused Deploy. The job runs when migrations are pending, no migration has succeeded, or the newest attempt did not succeed. It waits for no approval. |
| Deploy | after Migrate database, or dispatched with `-f release=<run-id>-<attempt>` (legacy public releases take a full SHA) | on `beast`, installs the main VM's `ge-release` watcher from the applied metadata before releasing, names the images by digest (reusing the merge's build), releases Zero first and waits for the Zero VM's report (a rollback releases Zero after the main VM), writes the release to the bucket (each set script uses IAP SSH as beast's login to stop the VM's agent before its write and restart it afterwards), points the `ge-plugin-run` job at its image, moves beast's orchestrator and checks it stays up for 30 s, records a GitHub Deployment. Its separate `gateway` job, which does not run on a rollback, applies the LiteLLM gateway's and runtime facade's Cloud Run services, their mounted secret versions, and the direct database URL secret with its gateway access grant when `infra/litellm/` changed since the last successful `gateway-release` Deployment (2026-11-30; the facade since 2026-12-01), then turns red on what a fresh plan of that root still shows. Its `terraform` job, which also skips rollbacks and pauses with `DEPLOY_PAUSED`, applies every root `infra/terraform-roots.toml` gives it, `infra/control-plane/dev` and then `infra/gcpbatch`, after `terraform_roots.py check-plan` finds no secret version its saved plan loses, turns red on what a fresh plan still shows ("After a merge that changes the VM's config"), and then runs `scripts/sync_vm_startup.sh` to rerun `ge-dev-zero`'s startup script over IAP SSH whenever `ge-startup-hash` metadata differs from guest attribute `ge/startup-hash`, checking `ge/startup-hash` once afterwards (2026-12-02, STA-197; the main VM keeps its manual rerun step); the release job starts only after it ends, whatever its result, since the release reads main VM metadata such as `ge-zero-instance` that the apply writes. As the last step of a release that landed (a skipped older merge prunes nothing, and Zero's image is skipped when a rollback could not point the Zero VM), inside the release's turn, the release job runs `scripts/prune_hosted_images.py --delete`, which keeps each hosted image's two newest `sha-` builds and deletes every older version, by exact package name (2026-11-10). It also keeps the release's own build and every build whose commit descends from the release's (`git merge-base --is-ancestor`), because a queued release reuses its merge's push, and a release that rebuilt an older commit's image gives that build a newer creation time: on 2026-11-14 the 05:46 prune deleted `sha-71061008`, and its release failed at the Zero step with `not found`. A reused image carries each release's `sha-` tag. The cleanup also holds the current and previous successful release payloads' exact digests and their child manifests, and every `<registry>/<package>@sha256:` digest an eval bundle names, for any package. The step passes one `--keep-bundle` for each `packages/plugins/*/evals/generator/bundle.toml` it globs, so a new plugin's bundle needs no workflow edit (STA-327). On 2026-12-02 and 2026-12-03 the prune deleted the `plugin-run` build alert-triage's bundle pinned, which was older than the two newest builds, and no trial could pull its `FROM`. The hold lasts only while a bundle names the digest; alert-triage has had no bundle since its eval was deleted on 2026-12-06. Deploy records the release commit's `harbor-egress-sidecar` digest in `release.json`; `ge-release.sh` writes `GE_GCPBATCH__EGRESS_SIDECAR_IMAGE` into `deploy.env`, and the API/worker read that digest. Payloads without the key keep the configured `:main` tag. Each Deploy reads the bundles in the checkout its workflow starts from, so a re-pin lets the next prune delete the old digest. A bundle the prune cannot read, or one that names a registry reference without a full `sha256` digest, stops the pass before any registry call, as a bad payload does. If the previous successful payload is unreadable, the release skips cleanup. The prune reads those tags from the paged `gcloud artifacts docker tags list`, since `images list --include-tags` names at most 100 tags a version and one such build would have collected 154 in the 30 days to 2026-11-16. The descent hold forks one `git merge-base` per tag, which took 6.5 ms on 2026-11-16, so those 154 tags add 1-2 s to a pass. A tag whose commit the checkout cannot place is judged by age alone; a checkout that cannot place the release itself, or a shallow one, prunes nothing, and the step warns; a dry pass (no `--delete`) reports such an image as not pruned and goes on to the next. A delete counts as refused only when its version is still listed afterwards, since beast's login may start a delete it cannot read back. After the prune, Deploy resolves the Error Reporting group a merged fix names: it reads the pull request's `Error-Group:` marker, impersonates `alert-triage-resolver`, changes only `resolutionStatus`, and turns every failure into a warning. When the deployer cannot mint the resolver token, it marks the pending checkpoint retry and copies it to the fresh object too, so the next deploy retries those groups instead of resolving them unresolved |

A private-repository merge wakes Build with a no-input dispatch (ADR-0028 decision 9),
sent by the owner or by the release-trigger App, whose actor id the owner stores in the
repository variable `RELEASE_TRIGGER_ACTOR_ID`; with it unset the App's dispatch is
skipped. The run builds `main`'s tip and is titled `Build images <sha>`, so Migrate's
preflight and the healer read it like a CI-started one, and what it built ships with the
next tick, release or Release now.

With `HOSTED_READER_APP_ID` set, a dispatch looks up the latest matching public
CI push for that SHA and requires success before selecting hosted sources.
A checked hosted SHA that differs from production can trigger a build on its own.
Without the reader, a dispatch checks the public diff and skips the CI marker.
Migrate checks CI in its `migrate` job, which a release with no pending migration
can skip. Build's cancel-older leaves dispatches alone. Admission refuses a
dispatch whose tip has moved.

Dispatches that `pending` admits share the concurrency group `build-images-dispatch`;
every other Build has a group of its own. Migrate and Deploy still admit the owner alone.

The surviving release moves production's code and schema together. Migrate runs before Deploy,
because workers require the effective Alembic heads to match. Release → Migrate → Deploy
uses two of the three `workflow_run` levels GitHub allows. Migrate follows Release by
`workflow_run` rather than running on the `release` event, because that event's ref is the
tag, and the migrator's GCP trust policy and the `database-migration-dev` environment admit
only `main`. Migrate starts from the hourly schedule, from a Release run the `release`
event fired, or from a dispatch. For a release, the preflight on a hosted
runner before any self-hosted checkout refuses a commit that is not on `main`, or that has
no Build images run whose `build` job succeeded while the images it carries changed since
the last production release (ADR-0028 decision 4). A tick puts the same test to each commit
from `main`'s tip back to the last release's own and takes the first that passes, so a tick
with nothing newer built ends on the last release and finds nothing to ship. With no release
on record it judges the tip alone. A refused run migrates nothing, and
Deploy never runs. A ship whose commits change neither the images nor a migration (docs,
workflows) ends with Deploy finding nothing to release: the migrate job runs only when a
migration is pending, and Deploy's `apply` job only when something deployable changed, so
neither opens its Deployment. A tick, a release or a dispatch runs only for actor
`130847618`, because the triggering actor carries through each `workflow_run`: a release
published from another account is skipped at Migrate's `pending`. A tick's actor is the
account that last changed the `schedule:` cron line, so a tick that Migrate's `pending`
skips with no pause set means another account changed that line, and ticks resume once
the owner's own merge changes it again.

Production ships on its own every hour: the scheduled `Migrate database` run ships
`main`'s newest built commit since the last successful release. A tick that arrives while
the tip's images are still building ships the newest commit behind it that is built, and a
later tick ships the tip. Its preflight log lists each commit it passed over with the
reason, then `Shipping <sha>`. A tick
with nothing to ship opens no Deployment at all: Deploy's `pending` job marks it a no-op
when the gateway (against its own last apply, not the release's commit) and Terraform
decisions find nothing to apply. The [host image job](#sandbox-host-image-bakes)
can run without opening a Deployment. A failed attempt, or one a pause never made,
runs its job. The
GCP trust policy that lets a tick authenticate applies only from a Deploy, so run Release
now once after the merge that adds the tick: a tick that finds a migration pending before
that fails at authentication, changes nothing, and the next tick (or that dispatch) ships
it. Release now, for the principal and the orchestrators during an outage, is the
dispatch below. A Migrate run that reaches its job starts it without an approval, since the
`database-migration-dev` environment names no reviewer
([migrations runbook](approved-database-migrations.md#release-sequence)), and later Migrate
runs and Deploy's `apply` jobs queue behind it in the `production-deploy` group, which keeps
every waiting run (the `migrate` job's `concurrency` in `migrate-database.yml`).

A published release still ships one chosen `main` commit at once. Not every merge has a
built image: Build skips older commits a newer merge superseded,
and a Build that found nothing changed since the last release succeeds with `build`
skipped, so it pushed no images. This lists the built ones:

```bash
for id in $(gh run list --workflow build-images.yml --branch main --status success \
    --limit 10 --json databaseId --jq '.[].databaseId'); do
  gh run view "$id" --json displayTitle,jobs \
    --jq 'select(any(.jobs[]; .name == "build" and .conclusion == "success")) | .displayTitle'
done                                                 # "Build images <sha>"
gh release create "r$(date -u +%Y%m%d-%H%M)" --target <sha> --generate-notes  # full 40-character SHA
```

`--target` takes that full SHA, never `main` or a short SHA: GitHub creates the new tag
at it, and Release refuses a release whose target is not a full SHA or whose tag sits on
another commit (a tag that already existed keeps its own commit), so Migrate never starts;
cut it again under a new tag.

A release of a commit that was not built, or is not on `main`, is refused up front by
Migrate's preflight, which looks up that commit's successful Build images runs by commit
(every page, so an old built commit still passes), so it changes nothing; release the
newest built commit instead.
An infra-only batch (Terraform roots, `infra/litellm/`) needs no build: the preflight
admits a commit whose `build` job skipped when `deploy_decide.py pending`, given the
arguments Deploy's decision reads from `last-release.sh pending-args`, finds nothing to
build, and refuses a skip made while images were needed, such as a superseded run's. After
a failed production attempt those arguments carry `--retry`, Deploy retries the release,
and a skipped build is refused, so release a built commit until a release succeeds.
Behind it, Deploy's `terraform` and `gateway` jobs run after `build` and only when it
succeeded or skipped (an infra-only release skips it), so a failed build still applies no
infrastructure. Only a
commit whose tree holds `release.yml` can be released, and a prerelease ships like any other.

To deploy `main` by hand, run
`gh workflow run migrate-database.yml`: it makes the same decision as a release, so it
starts the migrate job only when a migration is pending, and Deploy follows
unless `DEPLOY_PAUSED` is `true`.

`.github/workflows/release-healer.yml` serializes the events listed above in
`release-healer-arm` and runs `infra/beast/arm-release-healer.sh` on beast.
The script stops `ge-release-healer-deadline-*.timer` units. It accepts exit 5
if a timer disappears during the stop. Other nonzero stop results fail the job
before it arms a replacement. Each arm uses a fresh name so a previous transient
service can remain loaded while systemd collects it.

The script uses `systemd-run --user --collect --on-active=20m5s` to schedule
`systemctl --user start --no-block ge-release-healer.service` once, five seconds
beyond the healer's 20-minute stall threshold. It passes through `XDG_RUNTIME_DIR`
or uses `/run/user/$(id -u)` when unset or empty.

If Build is still open at the deadline, the healer can leave it alone.
A later eligible failure arms another deadline. Success and skipped completions
do not. If a repair is still needed after GitHub closes the run and no event
arrives, run `systemctl --user start ge-release-healer.service` on beast.
The service runs from `~/ge-release`. `infra/beast/release.sh` retires the old
recurring `ge-release-healer.timer` and links the service when present.
Failed push CI and Migrate runs stay outside the healer's scope (ADR-0028).

The healer and release share `~/.local/state/ge/healer.lock`; the release waits up to
four minutes before changing its worktree and holds the lock until the service is linked.
Before checkout, the release stops a loaded service whose command lacks that lock, whether
or not the timer exists. A manual start of the old unit can race checkout before reload,
including after a rollback to an unlocked unit. Stopping an old service can interrupt a sent
repair before its marker is written, so a later explicit run can repeat it. The service's
four-minute start timeout includes its lock wait and repair; a timeout stops that invocation.

For CI or Build repair, the healer acts only when `main`'s tip has a green push CI by actor `130847618` and no
CI or Build run is still moving. A run counts as moving while a job is unfinished, it waits
on approval, or its last job ended under 5 minutes ago: healthy runs closed within 8 seconds
of their last job, but on 2026-10-19 a Build run read in progress for 22 minutes after its
jobs ended. Otherwise, 20 minutes after the chain stopped, it sends one repair as the owner
through beast's `gh` login, chosen by where the chain stopped:

| Where the tip's chain stopped | Repair |
| --- | --- |
| No Build images run (a lost CI event) | Re-run the tip's CI run, whose completion starts Build |
| Build images failed or was cancelled | Re-run that Build run |
| Build still open after its jobs ended | No rerun while open. Check for a new deadline if GitHub closes it with a failure |
| Build images succeeded | Nothing; a release ships it |

The healer repairs each workflow at most once per commit. It records each repair under the
worktree's `.ge-data/release-healer/`, because a re-run can appear late. A second failure is
in the journal for the owner. Just before sending, the healer re-reads `main`'s tip and
sends nothing if it moved; start the service again to judge the new tip. `DEPLOY_PAUSED` does not stop a
CI or Build repair, since neither workflow reads it; it holds only the landing dispatch
below, and an unset variable reads as not paused, as in the
workflows. A tip with no push CI is only logged. The landing site gets its own rule, since
`deploy-landing.yml` still deploys on merge. After acting on the CI or Build decision, the healer
reads the landing workflow's push paths from the tip it is comparing. For an owner merge
with green push CI, it waits 20 minutes from CI creation and dispatches once if a landing input
changed since the last successful deploy. An active landing run, or an existing run or recorded
repair for the tip, holds the dispatch. The healer records its decisions in
`journalctl --user -u ge-release-healer` on beast.

A release or migration run counts as successful when its Deployment's newest status is
`success` or `inactive`: GitHub writes `inactive` only over an earlier `success`, when it
retires that Deployment. At 2:42 PM EST on 2026-11-10 it retired all 762
`main-vm-release` Deployments at once. `last-release.sh`, which then accepted only
`success`, read every Deployment's statuses, used up the GitHub App installation's API rate
limit, and ran Build images' and Deploy's decide steps past their 5-minute timeouts.
`last-release.sh` now reads both statuses as successful in its `state_of`, and Migrate's
`pending` scan reads each Deployment's status through it (`last-release.sh state <id>`).

With the hosted reader configured, Migrate writes `hosted-release.json` to
the `hosted-release` artifact of its own run. A paired selection names the
Build run and attempt, both repositories' SHAs and CI run IDs, the image
digests and the effective schema heads from the control-plane image row.
A public-only selection has a null release ID and payload. Deploy reads
the triggering run's artifact even when the migration job skipped. A missing
handoff stops that Deploy. A first pair or a changed hosted SHA with changed
images or schema can ship at the same public commit. An unchanged pair
still honors the normal public diff and retry rules.

A skipped `build` job has no record. Migrate can still select an earlier
successful build of that SHA. If only skipped jobs qualify, it reads
`last-release.sh last-payload`. A paired payload keeps its release ID,
both commits, digests and heads for migrations and application code.
Gateway and Terraform use the requested commit from the run title.
Without a deployed pair, selection stays public.

A manual Migrate dispatch skips the Build preflight. With the reader
enabled, a missing or expired record for a successful Build whose hosted
checkout succeeded stops selection with `missing selected Build record`.
If there is no successful Build for the commit, the dispatch selects public
scripts. On a database already carrying a hosted revision, a pending
upgrade fails with `Can't locate revision identified by` and the revision ID.
The failed migration Deployment leaves the database head unknown to
`last-release.sh schema-sha`. The next successful paired Migrate records
the effective heads and clears that hold. If no migration ran, a public
image reaching Deploy's `check-head` fails the comparison with the recorded
paired heads. Wait for a successful paired Build before dispatching Migrate.

Once Migrate's `pending` job has decided, Deploy follows even if `DEPLOY_PAUSED` is set
afterwards, because the migration may already have committed; a pause stops the next
release's chain. Deploy knows this from the Migrate run's conclusion alone: a Migrate paused
before deciding skips `pending` and concludes `skipped`, so Deploy never starts. Deploy no
longer reads Migrate's job list for it; on 2026-10-21 and 2026-10-22 that read came back
wrong three times in 40 runs and Deploy skipped #1150 without a word. Each automatic
decision now prints its reason (`deploy: ...`) in the `pending` job's log; a rollback
dispatch releases its commit without one. A decided chain that reaches `apply` while paused ships only if its
Alembic head differs from the last release's: a code-only one is skipped, so it cannot
undo a rollback, and a rollback never crosses a migration anyway (`check-head`). When the newest release attempt did not
succeed, the next release ships its commit again even if nothing changed since the last success.
To roll back, set `DEPLOY_PAUSED=true` first, so the next release cannot re-release the
head being undone. Look up `payload.pair.release_id` on the earlier successful
`main-vm-release` Deployment and pass it to
`gh workflow run deploy.yml -f release=<run-id>-<attempt>`. For a legacy
public release pass its full commit SHA instead. The dispatch runs while paused
and reuses the recorded digests even after the Build artifact expires.

**After hosted migrations have applied, recover with a combined release.**
Deploy refuses a public-only rollback because its effective heads differ
from the database's. A manual `mise run main-vm:release` bypasses that
comparison, but the public-only worker still refuses to poll. Use a
successful combined release whose heads match and whose images remain
available, or build a corrected pair with both migration chains.

Every release requires matching effective heads. `last-release.sh schema-sha`
reads the newest `task=database-migration` Deployment in `production`. A paired
migration supplies its release ID and recorded heads. For a public migration,
`python -m ge_api.db.schema_revision` reads the migrated commit's scripts
without executing them, using beast's own git login. No migration record means
an unknown schema. The newest run must have succeeded because a failed run may
have committed its upgrade first
([approved migrations](approved-database-migrations.md)). The check also stops a
release when a later release's migration took the shared queue before it. An
unpaused automatic Deploy skips its release, instead of failing, when that migration's
commit is a strict descendant of its release commit; the migration's own Deploy ships it. A
manual or paused Deploy still requires a known, compatible schema before applying.
Clear `DEPLOY_PAUSED` once the fix is on `main`. A release published while paused is
skipped at Migrate's `pending` and nothing retries it (the healer no longer dispatches
Migrate), so after unpausing, cut the release again for the same commit under a new tag;
cut again too when a release's Migrate failed, since a re-run Migrate skips `pending`
(`run_attempt` 1 only) and Deploy skips a re-run Migrate's run.

When `main` moves, or releases overlap, mid-chain:

- Migrate's `migrate` job and Deploy's `apply` job share the `production-deploy` queue, which
  runs one at a time and keeps every waiting run (`queue: max`, up to 100). A migration
  waits for a running `apply` to finish, so it never changes the schema under one. A
  waiting rollback also keeps its place; cancel the runs ahead of it if it cannot wait.
  An `apply` waiting for `beast` while it is offline holds migrations too, until it is
  cancelled or `beast` returns.
  Deploy's `billing` job (`billing-job-image`) queues alone, where GitHub keeps one waiting
  run and cancels it when the next arrives. Runs that decide there is nothing to do skip
  the mutation jobs.
- A migration applied outside that queue, such as one run by hand, can still land after
  Deploy checks the schema. A worker starting against different heads logs
  `worker refused to poll: database schema mismatch` and re-executes in the same process. The VM can still
  report `healthy` if the API and web checks pass and the running containers'
  names, restart counts and states stay unchanged. Check the worker logs
  and confirm that the release matching the migrated heads ships.
- Build checks the CI-tested SHA against `main` on a hosted runner. The current SHA's
  admission job uses each Build's titled commit to find strict ancestors and checks
  their jobs before requesting cancellation. Only runs with a queued or absent
  Beast `build` job are eligible. A jobs read that fails prints its stderr; a failed
  cancel, or a list that cannot be read, names the run or status in a notice, and that
  older run is left uncancelled. Deploy's skip rule below still refuses an older
  release. Beast builds an admitted commit even while newer
  CI is pending. A job that starts between the job lookup and cancellation request
  may be cancelled after it starts.
- A Build that hosted admission finds stale records both SHAs and requests its own
  cancellation. If GitHub has not stopped it within 60 seconds of that request,
  the step fails. That commit then has no images, so a release names a commit whose
  Build succeeded. The newest migration decision covers changes since the last applied run.
- Release and Migrate carry the tag's commit to Deploy in their run names.
  Each run's own `head_sha` is the tip when it starts. A dispatched Migrate
  uses `main`. A tick's run name holds the tip it started from, so Deploy reads the
  commit it chose from that Migrate run's `tick-commit` artifact.
  For an infra-only release reusing a deployed pair, trace the
  application's commits in `hosted-release.json` and infra by the run title.
- Deploy's `apply` queue does not keep release order, so an automatic release whose commit
  the last successful release, or the newest attempted one (a failed release may already
  have moved the VM), already contains is skipped instead of rolling back
  (`deploy_decide.py superseded`). At one public SHA the Build run number
  orders pairs, then the attempt orders reruns. A rollback dispatch bypasses
  this ordering.
- A Migrate run whose commit `main` has moved past still migrates when no migration
  landed since (`infra/main-vm/require-migration-head.sh` compares the versions tree and
  Zero publication list), as a release of a commit behind `main`'s tip does; GitHub queued
  runs 15-30 minutes on 2026-10-19 while merges landed, and the exact-tip rule refused every
  one. A newer migration refuses it at the first guard, before Migrate opens its production
  Deployment, so the refusal records nothing and holds no later release; only a failure
  after that Deployment opens makes releases wait until a later run migrates.

Public-only Deploy reuses the `sha-<commit>` digest Build images pushed on merge when the registry says it exists, builds
when it answers "not found", and stops on any other registry error rather than overwrite
the tag. The root `pyproject.toml`, `.python-version` and `.nvmrc` count as deployable, since the
image builds and beast's `uv sync` read them, and so do `infra/beast/` and
`scripts/release_healer.py`, which beast runs from its release worktree: a healer-only fix
reaches beast through Deploy's `release.sh` like any other.

#### Tracing a release

Start from the release's commit (`gh release view <tag> --json tagName,targetCommitish`, or
`git rev-list -n 1 <tag>` after a fetch, since `targetCommitish` can be a branch name) and
list each workflow's runs (`gh run list --workflow <file> --limit 20 --json
databaseId,displayTitle,headSha,status,conclusion,url`) for `release.yml`,
`migrate-database.yml` and `deploy.yml`. Release (`Release <tag> <sha>`), Build images and
Migrate database name the commit as the last word of their run titles, and a Deploy run's
title names the Migrate run it followed (or a rollback's release). A tick is the exception:
both titles name `main`'s tip when it started, and the commit it shipped is the
`Shipping <sha>` line in its Migrate `pending` log; a merged PR reaches
production in the first release whose commit contains its merge commit; a Migrate or Deploy run's `headSha` (and Actions' own
`task=deploy` Deployment on `database-migration-dev`) can be a newer `main` tip, so read
the migrated commit from Migrate's explicit `task=database-migration` Deployment in `production`
(or its log) and the released commit from Deploy's log (`gh run view <id> --log`, the
`"commit":"<sha>"` fields). A badge is not evidence: Migrate is proven by its log's
repository head and `0 pending` or by its pending job deciding nothing changed, and Deploy
by the released commit or by its `pending` job deciding `deploy=false` (its `apply` job
skipped). Never infer a no-op from the release's own paths: `pending` diffs everything since
the last successful release and retries a failed one. Report build, migrate, deploy and browser checks separately, and keep
following a run that is still going. Check that the release's Deploy `terraform` and
`gateway` jobs ran: an older release published close behind it can replace either of them
while it waits (the job shows `cancelled` with no steps), leaving production without the
newer commit's change there. `apply` is never replaced; in an older release it skips its
steps when a newer release or migration already covers it. The healer repairs eligible CI and Build runs and may dispatch landing, but
does not repair cancelled release jobs; cut a new release of the newest built commit.

A release of a commit that lacks a migration already on `main` is refused by
`require-migration-head.sh` before Migrate opens its production Deployment, so it records
no failed migration run and holds nothing: release `main`'s newest built commit, waiting
for a fresh migration's Build images run if needed.

When a failed-job Deploy rerun reports that it deferred to a newer migration,
follow that commit's Migrate and the Deploy triggered by its successful
completion. The older rerun has skipped its release. In the STA-344 incident,
Deploy 47135793591 read Migrate 47141560111 while it was still in progress.
Migrate then succeeded and triggered Deploy 47141946777, which released both
commits. A failed migration still holds deployment as described in
[approved migrations](approved-database-migrations.md).

A network blip no longer fails a release stage by itself. `scripts/retry_network.sh` runs
a `gh` read or Deployment status POST (in Deploy, Migrate's guard, deployment scan and
deployment status POSTs, and
Build images' admission step, whose cancel POST already treats a repeat's 409 as
"conflicted"), a `terraform init`, plan (a root's and its re-plan, and the gateway's) or
state read, or the `docker buildx build` again, after pauses of 2, 4 and 8 seconds (three
retries, four tries), when the command failed and its stderr names a network error
(`network is unreachable`, `Temporary failure in name resolution`, `error connecting to`, a
timeout or a reset). Each retry prints a `::warning title=Network retry::` line, so a green
run that retried says so in its log, except that Deploy's "Record the previous successful
release" step discards its lookup's stderr, so a retry there is silent. Any other failure,
or a blip that outlasts the last retry, fails the step as it did before. A terminal build
skips the helper, to keep buildx's own progress.

The helper never wraps `terraform apply` (a drop mid-apply can leave a partial apply that a
second run would hide), the four Deployment-create POSTs (Deploy's three release tasks and
Migrate's `database-migration`; a repeat would open a second
Deployment), the `terraform` job's two status POSTs (that job checks out the deployed
commit, which can predate the helper), `gcloud`, `uv`, or the other calls in
`build_hosted_image.py`. A plan takes the state lock too, and a lock a dropped try leaves
held stays held with or without the retry. `hosted_build_record.py` wraps the
ref and CI reads and captures their stderr, so those retries are silent. It
reads artifact metadata and binary zip archives without retries.
An operator can start the `release_healer.py` service again. A test lists
every file that calls `gh`, so a new caller is wrapped or named with its reason. The
incidents behind it were Deploy 46799254696 (two attempts) and Build images 46801298160 on
2026-12-02 (STA-198); the issue puts beast on Wi-Fi only, which was not re-checked here.

For a superseded Build, find the two SHAs in its admission summary or its run ID
in the replacement Build's summary. If the newer tip's CI fails, the superseded
commit waits for the next eligible main push or a successful rerun of the owner's
tip CI. It has no images, so release the replacement instead.
The release healer waits for successful owner CI on the current tip. A tip pushed
by another actor needs a new owner push before it builds. Follow
a release of the replacement through Migrate and Deploy using its own titled SHA.

When a stage fails, read its failing step (`gh run view <id> --log-failed`) and check
whether a newer release already superseded it, then act under the rules above. A failed
Build is re-run (the healer can do it for `main`'s tip), and the release then names a built
commit; a release of an unbuilt or off-main commit stops at Migrate's preflight, and a new release
of a built commit replaces it. A failed migration
follows [approved migrations](approved-database-migrations.md) (a rerun of its failed run
never starts Deploy, so cut a new release or dispatch Migrate), and a bad release is rolled
back as described above.

Build images and public-only Deploy pass the job's token to `build_hosted_image.py` as `GE_RELEASES_TOKEN`, because a build resolves its baked CLIs from GitHub's releases and an anonymous lookup shares 60 calls an hour per address. It is not passed as `GH_TOKEN`: beast's git gets GitHub logins from `gh`, which reads `GH_TOKEN` first, and the job's token cannot clone the private `harbor-patches`. A failed build ending in `releases are unavailable` means that lookup failed; rerunning the failed Build images run builds that commit again, so a release can name it.

Localhost reads the shared Cloud SQL database unless it runs the isolated stack
([isolated worktree dev stack](isolated-worktree-dev-stack.md)), and a fast-forwarded
local `main` can be ahead of the last release's migration, so a missing column on
localhost is that gap: it closes when a release carries the migration and its run verifies. A local
`mise run migrate:status` failing with `iam.serviceAccounts.getAccessToken` says only that
this machine cannot impersonate the migrator; Actions migrates with its own workload
identity.

Set up once:

1. Register beast as a repository runner with the label `beast` (Settings → Actions →
   Runners), running as the user that owns `~/ge-release`, with `docker buildx`, `uv`,
   `gh`, `gcloud` and `jq` on its path and `gcloud auth configure-docker us-east1-docker.pkg.dev`
   done for the pushing account.
   `release.sh` also needs the Temporal CLI: `temporal` 1.8.2 in `~/.local/bin` (the
   `[temporal_cli]` pin in `infra/temporal/release.toml`; download its `url`, check its
   `sha256`, extract `temporal`). Without it every deploy exits 70, naming the missing CLI.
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
5. `ge-ingest retag-deployment --from local --to prod` moves the laptop's job rows and
   plugin analyses to the VM's deployment (`--dry-run` counts them first). It reads
   `analyses.deployment`, so apply migration `c4e8a1f6d203` first (`mise run migrate`).
   Run groups keep `run_groups.deployment`, the stack that launched them (a group an
   older API left NULL is stamped with its jobs' stack first), so their human reviews
   keep their scope and saved decisions; the VM worker prepares them from then on.
6. Set `DEPLOY_PAUSED=false` and run `gh workflow run migrate-database.yml`; Deploy
   follows it and releases `main`. The VM worker
   takes the control lease for `prod`, ensures its Schedules and starts its dispatcher.
7. Bind the owner's WorkOS subject to `dev-admin` with the owner-mapping script
   ([identity lifecycle](workos-identity-lifecycle.md)); never by email.

**Rollback.** Before step 3 nothing has changed: restart the laptop services. From step 3 on,
undo what was done, newest first:

1. After step 6: cancel any executing plugin run and wait until `gcloud run jobs executions
   list --job ge-plugin-run` shows none running, then release `none` and wait for
   `none stopped`, so no `prod` dispatcher or sweep runs. A plugin run cancelled after
   `prod` stops keeps its execution running and its secret until the job's timeout.
2. After step 5: let `prod`'s in-flight jobs finish or cancel them (`retag-deployment`
   refuses in-flight rows and executing plugin runs), then
   `ge-ingest retag-deployment --from prod --to local`, `--dry-run` first.
   It hands every row, including jobs the VM created, back to the laptop's deployment.
3. `ge-ingest credentials migrate-store --from kms --to file` rewrites the references back;
   the file vault was never modified, and any secret registered after cutover is copied back.
4. Restore the credential ref and restart the laptop from the `.env` saved at step 2.

## 6. Logs and access

- Logs: Cloud Logging, `resource.type="gce_instance"`, filtered on the container's
  `com.docker.compose.service` label, which the `gcplogs` driver copies into each entry.
  `mise run main-vm:logs` streams them into `logs/prod-<service>-<date>.log` beside the dev
  logs, resuming where the last run stopped in a cursor per `(project, instance, zone)` named
  `logs/.prod-logs-<project>.<instance>[@<zone>].json`; a first run after this key change ignores
  old hyphen-joined cursor files and starts from `GE_LOGS_SINCE`, so lines inside that window can
  repeat and older lines not covered are skipped unless `GE_LOGS_SINCE` reaches back to the last
  cursor (`GE_LOGS_SINCE` sets how far back a first run starts, default `10m`, for example `2h`;
  delete `logs/.prod-logs-*.json` to start fresh; old hyphen-joined `.prod-logs-*.json` and `.lock`
  files are no longer used and can be deleted). The stream writes log and cursor files with
  mode `0600`. Each stream keeps its own cursor lock. Streams and `mise run main-vm:logs:prune`
  share `logs/.prod-logs.lock` because different projects and VMs write to the same dated files.
  Stop older collectors and back up interrupted output before upgrading. Old offsets cannot
  distinguish later writes by another collector. On first use the collector rolls back
  pending writes in current cursors before recording completion in `.prod-logs-migrated`.
  A cursor read I/O error or a failure to recover embedded offsets stops the command
  before it loads a stream, appends or prunes. Fix the reported file and rerun the
  command. It retries migration under the shared lock. Malformed JSON supplies no
  offsets and blocks only its own stream on load.
  Leave the marker in place. After migration, a cursor read error or a restored cursor
  with old offsets stops only its own stream. For old offsets, stop the collectors,
  back up the cursors and dated logs, and compare the interrupted append with the
  original log entries. Reconcile partial or duplicate lines and restore the matching
  cursor without pending offsets before restarting. Applying old offsets can erase
  later writes.
  Under the shared lock, the collector recovers `.prod-logs-*.*.json.pending` journals
  before loading a cursor, appending or pruning. It truncates unfinished writes to the
  saved sizes or finishes renaming a committed journal to the cursor. An unrecoverable
  journal stops these operations and the error names the file. Keep the journal when
  investigating. Use regular files for logs, state and locks. The collector refuses to
  follow symlinks when opening them.

  Live collection needs [gcloud live tailing](https://cloud.google.com/logging/docs/reference/tools/gcloud-logging#live-tailing)
  with the alpha component and gRPC. After reading history, the collector runs
  `gcloud alpha logging tail`. After committing the first batch, even a duplicate,
  it reads history once more through the time of that read. Like replay, this
  starts two minutes before the saved position or at the initial lookback floor,
  whichever is later. This catches entries that became readable after the initial
  query. The tail stays open and the replay position stays put.
  If the tail stays idle, a line received between history and subscription can wait
  indefinitely for a delivery, suppression warning, exit or restart.
  The collector replays history before reconnecting on suppression, exit or once
  new deliveries in that subscription span five minutes of receive time.
  The cursor keeps live insert IDs until history advances, then drops IDs
  at or before the start of the two-minute overlap. Bursts and slow history progress
  can still grow the cursor. The script's `--once` reads history
  through ten seconds ago without starting a tail. Each `gcloud logging read`
  has 240 seconds to finish. A timeout fails `--once` or closes any active tail
  before retrying in live mode. A failed read or nonzero tail exit delays live
  retries by 50–100% of `--interval` (default 5 seconds). The interval must be
  finite and greater than zero. Fractional seconds are allowed.

  Pruning deletes dated production logs older than 14 days,
  then the oldest until the rest fit 2 GB. It counts and deletes regular files only: a
  folder or symlink named like a log stays, and a link's target is not sized. `--days` and
  `--max-mb` take a whole number of 0 or more, and `--days` needs a cutoff date that
  `datetime.date` can represent. A negative or non-integer value, or a `--days` value with
  no such cutoff, is a usage error before anything is deleted. `--since` (`GE_LOGS_SINCE`)
  takes 0 or more of `30s`, `10m`, `2h` or `1d`. A lookback is a usage error before
  anything streams when its first-run bound is a timestamp that `rfc3339` writes and
  Python cannot read back. On Linux with Python 3.13 that is any year before 1000, because
  `%Y` leaves the year unpadded. Cloud Logging keeps what a
  deploy's container replacement drops from `docker logs`.
- Shell: `gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap`.
- Release state: `gcloud storage cat gs://<project>-main-vm-release/release.json` for what is set, and `journalctl -u ge-release` in the shell above for what the VM did with it (reports are Pub/Sub messages, not stored state).

## Task QA runtime callbacks

Set `GE_WORKER_TASK_QA_API_URL=https://dev.standardenvs.com` in
`ge-main-control-plane-env` and `/etc/ge/control-plane.env`, then recreate only the
worker with the active `/opt/ge/compose.yaml` and `/opt/ge/deploy.env`.
The URL alone is insufficient: before the web catch-all, the `ge-main` tunnel must
route `^/task-qa/runtime/[0-9a-fA-F-]{36}/[0-9]+/(next|events|tools)$` to
`http://127.0.0.1:8001`. These routes validate the per-generation capability;
ordinary session, settings and browser routes retain the web sign-in boundary.
An invalid capability must return 401 from the API, not a sign-in page.
`GET /events` carries runtime command SSE and `POST /events` ingests transcript
events; both use `X-QA-Capability` through that existing tunnel path. Command
keepalives preserve the connection without reading database state. After the main
VM reports its release, `deploy.yml` updates the plugin-run job image. Legacy
generations drain within their 110-minute lifetime.

Apply `infra/gcpbatch`'s `worker_plugin_secrets` condition before retrying a turn:
it permits `ge-plugin-` and `ge-task-qa-` secrets. The plugin job's existing account
receives access only to the current generation secret. Verify a real answer and
retained native/ATIF artifacts; green image builds do not prove callback reachability.

## 7. Acceptance

- A signed-out visitor at `/`, `/benchmarks` or any other page sees only the sign-in page,
  and `/api/ge/datasets` answers 401 (sign-in required since 2026-09-30).
- The owner invites a friend's email from Settings → People; the friend signs in with a
  code, Google or GitHub and arrives as a contributor.
- A gcpbatch trial launched from the hosted UI is graded; the docker lane shows the
  allowlist reason.
- Cloud Logging shows entries labelled `api`, `web`, `worker`, `score-worker` and
  `finish-worker`.
- The API's startup log has no `capability off:` line, and an admin's
  `GET /health/capabilities` lists nothing `off` (below).

## Deployment switches and the capability report (2026-09-30)

Every hidden control a deployment turns on is a row in
`packages/ge-core/src/ge_core/deployment_switches.py`: `required` (dev and prod),
`prod-only`, `dev-only`, `dataset-worker` or `off`, each non-required row with its reason,
and an exact template value where it is not a secret. A `dataset-worker` row is set only in
beast's dataset worker env, so the API's report reads it off by design. Tests hold
`infra/main-vm/env.example` and `.env.local.example` to the rows, hold `infra/beast/env.example`
to the `dataset-worker` rows, and fail when a new bool control defaulting off has no row, so
the next switch costs one row. At startup the API logs one `capability off:` warning per
switch that should be on, CLI a model catalog needs that is missing from `PATH`, and Harbor
install that cannot prove its pin (the chain is in `okf/architectures/harbor-fork-chain.md`,
manifest `/opt/ge/harbor-wheels.json`); lanes and platform catalogs follow from a background
task. `GET /health/capabilities` (admins only) returns the same list plus harness-registry
admission; `/health/ready` stays generic. `catalog:openrouter` reads `on` while its list is
stored, whatever the provider answers now; an outage shows as the worker's failed
pass and the admin Refresh's 502, not as `off` here. Since 2026-11-21 `catalog:openai`,
`catalog:anthropic` and `catalog:google` read the same way, except that each reads `off`
with `provider_unavailable` until the first sync writes its row. On the VM, docker is
`off_by_design`.
`GE_GCPBATCH__LEGACY_TREES_MIGRATED` is gone (#710, 2026-10-17): pre-U9 trees are read only
from the shared CAS, and a VM env file that still sets it is ignored.

Skill2Env conversion was removed on 2026-11-21, with its `skill2env.enabled` switch
and `skill2env.*` settings, so a VM env file that still sets `GE_SKILL2ENV__*` is
ignored. Its bucket prefixes and service accounts stay in Terraform until its tables
are dropped. See [Skill2Env](../architectures/skill2env-authoring.md#removal-2026-11-21).

## Beast's dataset worker

### Follow a dataset publication

Open **Dataset imports → Recent runs** and find the latest attempt for
the definition. On Beast, use the deployed CLI in the configured operator
environment. Replace `RUN_ID` with the attempt UUID.

```bash
cd ~/ge-release/services/api
uv run ge-ingest dataset-pipeline-status RUN_ID
journalctl --user -u ge-dataset-orchestrator --grep RUN_ID
```

| What you see | What to do |
| --- | --- |
| The local wait expired or the start response was lost | Check the run first. Leave a running workflow alone. A matching queued start can be redelivered under the same ID. |
| `import_snapshot` or `declared_objects_check` | Allow validation to finish. Snapshot counts can include repeated file references. Storage checks can report the entire batch at the end. |
| `object_upload` and a `stalled` warning | A minute passed without another receipt. Check for `recovered`, advancing counts or an error. A heartbeat alone does not prove a transfer finished. |
| `failed` with `dataset_upload_deferred` and `retry_at` | Leave the retained envelope in place. Follow the scheduled successor or resume early as described below. Other definitions can continue. |
| `publication_dataset_id` is present | Check that the expected name and version are current, the tasks are accessible and [images resolve](dataset-image-readiness.md). Track `replay_verified` and final status separately. |
| A stable digest mismatch, invalid pinned predecessor or definition drift | Inspect the source, catalog and refusal code. Correct the cause before a fresh submission. Retrying the same invalid input cannot repair it. |

The hosted setting `GE_STORAGE__UPLOAD_CONCURRENCY=4` limits simultaneous
writes per storage adapter. Sustained transport errors reduce new admissions.
Healthy writes restore capacity gradually. This setting does not cap total
bandwidth across processes. The manifest header counts as one transfer
outside the body inventory. `upload_progress.verified_bytes` includes reused
content, so use network metrics to measure traffic.

### Follow a deferred attempt

Use the run's `retry_at` for the next scheduled attempt. The object-level
`upload_progress.next_retry` describes pending objects within the inventory.
The first scheduled delay is two to four minutes. A finished attempt stays
failed. Find the next run whose `resume_of` matches its ID. If the scheduled
time is acceptable, no manual command is needed.

When connectivity has returned and the original authorized operator wants
to resume early, use the same CLI environment with administrator and owner
access. Replace `FAILED_RUN_ID` with the deferred attempt's ID and
`REQUESTER_ID` with your own `requested_by` value from the status output.
The CLI defaults to `dev-admin`. If your account is unavailable in the CLI,
use the authenticated resume API as the original operator. A different
requester receives `requester_changed`.

```bash
uv run ge-ingest dataset-pipeline-resume FAILED_RUN_ID --as-user REQUESTER_ID
```

The timer and this command share one successor. Follow its run ID. **Cancel retry**
stops a pending schedule. The run stays failed with `dataset_retry_cancelled`. Check for an already started successor
before cancelling active work. Starting a new independent import can
supersede the schedule. Keep the envelope until recovery finishes and let
the release service apply queued updates when protected workflows close.
See [ADR-0078](../adrs/adr-0078-dataset-recovery.md) for worker placement
and recovery conditions.

### Worker configuration

**MCP catalogue sync.** `infra/beast/env.example` sets
`GE_API_MCP_CATALOG_INDEX_ROOT=/mnt/HDD14TB/datasets/mcp-extract` for the dataset worker;
the MCP catalogue workflow reads `index.tsv` there and its `/mnt/ge-xfs/scratch` rows.

**Predecessor reuse (#2910).** `infra/beast/env.example`, the template for beast's
`~/.config/ge/orchestrator.env`, sets `GE_API_DATASET_REUSE_PREDECESSOR=true` (switch intent
`dataset-worker`). With that line, beast's dataset worker publishes a new dataset version
from the verified predecessor pinned to its run. `release.sh` does not copy the template
into that file, so an operator adds the line by hand: a merge or a release alone changes
nothing. The setting's default stays false. What reuse skips, what it still verifies and when it does
not apply are under "Reusing a verified predecessor" in the
[dataset loading pipeline](../architectures/dataset-loading-pipeline.md).

- **State:** the line has been in beast's `orchestrator.env` since 2026-11-28. A worker
  process has it only if it started after that edit. This prints 1 for one that does:
  `tr '\0' '\n' < /proc/$(systemctl --user show -p MainPID --value ge-dataset-orchestrator)/environ | grep -c '^GE_API_DATASET_REUSE_PREDECESSOR=true$'`
- **Code it needs:** the carried-object SHA-256 check shipped in `fa36fa6292` (#2962).
  Remove the line before releasing a commit older than that.
- **First use:** as of 2026-11-28 no publish had run on beast with reuse on. The first one
  that reuses a predecessor has its time per stage, and whether its published task digests
  equal the bundle's, recorded in issue #2910.
- **Turn it on or off:** add or remove the line. Then, with no `DatasetPublishWorkflow`,
  `DatasetImagesWorkflow` or `DatasetCliRunFollowupWorkflow` open, run `systemctl --user restart ge-dataset-orchestrator.service`
  and run the check above. A restart fails an open activity of any of the three, as described
  below, and `release.sh` waits for them only before its own restart. The unit file does
  not change, so it needs no `daemon-reload`.
- **Which path a run took:** `journalctl --user -u ge-dataset-orchestrator --grep
  'publish_progress run=<run id>'` lists the run's passes. A publish or replay on the full
  path logs `stage=import_object_check`; one that reuses its predecessor never logs it and
  starts at `stage=import_snapshot`. `dataset_publish_predecessor ... selection=pinned`
  alone does not show the path, because a full publish with a recorded pin logs it too.

Dataset publish, image builds, catalog sync and the submit-time registry probe run on
beast's orchestrator, natively, because image builds need beast's docker. It runs from
`~/ge-release`, a worktree of beast's checkout pinned to the release commit
(`git worktree add --detach ~/ge-release <commit>`, then `uv sync --frozen`, with `.env`
symlinked from the checkout; `release.sh` makes the link when it is missing and keeps a
`.env` written there), so development on beast never changes what it runs. The Actions
runner has no login session, so `release.sh` points `systemctl --user` at
`/run/user/<uid>`, which lingering keeps alive.

A restart would fail an open `DatasetPublishWorkflow`, `DatasetImagesWorkflow` or
`DatasetCliRunFollowupWorkflow` activity, so `release.sh` lists those three types in Temporal
first. While any is open it changes nothing
(the checkout and sync would swap the live process's code), records the commit in
`~/.local/state/ge/release-pending` and updates the copy of the script the unit runs.
The deploy first tries to restart `ge-release-apply`, since even a stopping unit can
still own that name. If restart fails, the deploy uses `systemd-run` to create the unit.
If both commands fail, the deploy reports both errors and the pending commit, leaves the
marker in place and exits 1. The deploy holds `release.lock` through dispatch. The unit
takes the same lock before changing the checkout.
A successful dispatch exits 0 with a `Worker restart deferred` notice. The unit waits on each open workflow (when the wait fails, the unit asks Temporal for the run's status: completed, failed, canceled, terminated, timed out and continued-as-new count as waited on, while a failed lookup, RUNNING or any other status exits the unit for the 60 s restart), then
runs `release.sh` for the newest pending commit; a listing failure restarts the unit after
60 s, a failed release ends the unit (systemd unloads it; the error is in `journalctl --user -u ge-release-apply`) with the commit still pending, and the next deploy
warns about a pending commit with no active, activating or reloading unit.
The unit and the deploy use the default paths, with no `GE_*` overrides forwarded.

For an immediate release over an open run, stop a waiting unit with
`systemctl --user stop ge-release-apply` first, then run `GE_RELEASE_FORCE=1 release.sh <sha>`.
An older commit stays pending if checkout, setup, restart or the worker's
settle check fails. Once the worker stays active with an unchanged restart
count, the release clears a different pending SHA under `release.lock`. A waiter
cannot restore the older revision if linking the healer then fails. A matching
pending SHA stays until the release succeeds.

`test_beast_release_decisions.py` checks the release branches, protected workflow query,
wait outcomes, pending commits, retries and CLI arguments with mocked shell boundaries,
real jq and temporary files. A separate Bash child exercises a failed recursive restart.
The tests omit real env parsing, systemd chains and the cross-process release race.

While a release waits here, the API already runs the new commit, so
an execution a dataset-run cancel starts may begin `prepare` on the old worker before the cancel lands;
the cancel still reaches it through Temporal and the run ends cancelled ([dataset loading pipeline](../architectures/dataset-loading-pipeline.md)).

The deploy's listing is tried again when it fails: four tries, waiting 2, 4 and 8 s between
them. Each failed try prints one stderr line with its number and the CLI's error. After the
fourth, `release.sh` prints `tailscale status --peers=false` and `tailscale ping -c 1 <endpoint
host>` (when `tailscale` is on the PATH) and exits 70. Deploys 43986114007 and 44003231752
(2026-11-17) each lost the call to a 5 s `context deadline exceeded` that Temporal's server
never saw. The cause of those stalls is not found. The unit's own release keeps one try,
because its exit 70 restarts the unit, and a missing `temporal` is not tried again.

It reaches the hosted server over the tailnet with its own `beast-orchestrator` pair
(`tls.sh client beast-orchestrator ~/.config/ge/temporal`). Put the overrides in
`infra/beast/env.example` into `~/.config/ge/orchestrator.env`. It names environment `prod`
with OIDC identity, because a `local` stack refuses the hosted endpoint and a deployed one
refuses `dev_header`. It also sets `GE_API_TAXONOMY_FALLBACK_TRANSPORT=none` ("Jev
decides", 2026-10-02), so taxonomy classification calls no fallback model: a
low-confidence Jev answer is kept as its best guess, an outright Jev failure is retried,
and task evidence goes to Jev only. `release.sh` still installs `agy` and `codex` at
their pinned versions into the release worktree's `.ge-data/tools/clis/bin`, and the unit
still puts that directory first on `PATH` (each run takes its CLI's update switch from
`pinned_clis.toml`'s `[update_off]` table), but taxonomy runs them only if an operator selects `subscription` again.
Its `GE_API_TAXONOMY_GATEWAY_URL` and `GE_API_TAXONOMY_GATEWAY_KEY` lines are empty (2026-12-22):
unset, classification calls OpenRouter on `GE_API_TAXONOMY_OPENROUTER_API_KEY`. Fill in both, then
restart the unit, to send it through our gateway on a saved key
([ADR-0087](../adrs/adr-0087-classification-through-the-gateway.md)). With one of the two set, a
dataset run fails as `taxonomy_classifier_not_configured`, naming the other. Then install the
user unit:

```
install -D -m 0644 infra/beast/ge-dataset-orchestrator.service ~/.config/systemd/user/
sudo loginctl enable-linger "$USER"   # start the user manager at boot, not only at login
systemctl --user daemon-reload && systemctl --user enable --now ge-dataset-orchestrator
```

The unit sets `LimitNOFILE=65536`, because the default soft limit of 1,024 stopped a
955-task publish mid-upload. It sets `TimeoutStopSec=90`, above the worker's 30 s shutdown
grace: a stage still running at the grace's end fails as a retryable `WorkerShutdown` and
runs again on the next worker, and one past the stop timeout is killed and retried after its
10-minute heartbeat timeout. `release.sh` restarts this installed copy but never refreshes
it, so a change to the unit takes the same `install` and `daemon-reload` by hand.

Only one orchestrator may point at the hosted namespace, because the dataset queue is
shared, not per deployment. With no poller on it, catalog sync answers 503 and liveness
fails open.

The orchestrator's environment file sets `GE_API_DATABASE_URL` to the IAM database
user and database, and `GE_API_CLOUD_SQL_INSTANCE` to the Cloud SQL instance; its
own ADC opens connections in-process using IAM authentication. With the instance
configured, the connector ignores the URL's host and socket path; without it, a
Unix-socket URL requires that socket on this host.

A dataset run's stage only moves forward, and the first write that finishes it (cleanup's
success, or the failure or cancel finaliser) is final. A start that reported an error does
not finish the run, because Temporal may have accepted it. Do not `temporal workflow reset`
a `DatasetPublishWorkflow`.
- On an open run, a replayed stage earlier than the stored one fails with
  `pipeline_run_stage_passed`, and the run is marked failed.
- On a finished run, a replayed stage fails with `pipeline_run_finished` and the workflow
  fails. A replay of only the finishing write (cleanup, or a cancel or failure finaliser) is
  a no-op, so the workflow can report success. Either way the run keeps its result.
Start a new run instead.

Two live attempts of `dataset_classify` on one run can both pay Jev for the batch in flight.
That needs attempt 1 to time out on heartbeat while its process lives. Attempt 2 then starts
in the same worker once it reaches Temporal, and attempt 1's next heartbeat (at most 60 s on)
cancels it. The duplicate spend is at most about 60 s of 8-wide calls, at about $0.0004 a
task (pararecover: $4.26 for 10,626 tasks, 2026-11-13), so cents per incident; it is
accepted. If it shows up in production, the fix is an in-process single-flight on the
provider call.

## Host state: none (2026-10-05)

No control-plane container binds a host data path. Each API container has a 1280 MiB
`tmpfs` at `/run/ge`. Each of `worker`, `score-worker` and `finish-worker` has 512 MiB.
`compose.yaml` sets mode 0700, uid 65532 and
`GE_DATA_DIR=/run/ge`, so every data-dir path points there and a file a
process writes is in memory and is gone with the container. The secret does not carry
`GE_DATA_DIR`; a value left in it is overridden by the compose file. Each of the four
runs with a read-only root filesystem, so a write anywhere else fails instead of landing
in the container layer on the boot disk, and `TMPDIR=/run/ge` sends a library's temp
files to the same folder. For private CLI proxy uploads, the control-plane
image sets `GE_CLI_PROXY_SPOOL=/dev/shm`. Docker gives each container its
own shared memory filesystem (64 MiB by default). An upload that exhausts it
returns 507 and leaves the API's scratch space available. The static guard
(`packages/ge-core/tests/control_plane_allowlist.toml`) lists the writers as `SCRATCH`:
a vendor CLI home per model-listing call, the worker's
catalog search build (54.3 MB a version on 2026-11-09), the CA certificate of a workflow's
database while the API tries one login there, and the GCS adapter's staged
download of the archive the API extracts the catalog search index from, or of a guide
seed's duplicate upload it verifies. Each is removed by its writer
before the call returns. The API keeps its `catalog-search/` copy.
A legacy swap briefly holds two versions (109 MB at the 2026-11-09 size).
The [Search v2 job](#search-v2-build-job) writes PostgreSQL rows and
the API no longer loads a second pair under `search-v2/`.

On 2026-12-31 the API lacked space to load the first 410,510-task snapshot.
At 03:40 UTC the mount had 427,757,568 bytes free. The GCS adapter stages the
224,671,819-byte archive in `TMPDIR` while extracting 306,576,957 bytes.
With the previous pair still open and 109,113,344 bytes
in `catalog-search/`, a same-size reload needs about 903 MiB. That leaves
about 377 MiB for growth, a legacy reload and other scratch.

The limits apply as files grow. During a release, `ge-release.sh` can run two
API containers at once, each with its own mount. On 2026-12-31 the VM had
4293 MiB available with one API using 880.5 MiB. Allowing for another API at
that usage and two full mounts leaves roughly 853 MiB for other growth.
This estimate counts existing scratch again.

The worker serves the shared, control and import queues (`GE_WORKER_SERVES`, set in the
compose file's worker service, not the secret), never a host queue, so it makes no host-queue
marker and no lock file; the database lease refuses a second control worker. The
`score-worker` container serves only the score queue, so a retry's rescoring has its own
process (`okf/runbooks/worker-loop.md`). The `finish-worker` container serves only the finish
queue, so walking a large run tree stalls no workflow task. It also re-reads stale traces and
trial records once at its start. While it is down, finished jobs
wait as running on that queue and nothing is lost. All of it arrives with the
compose file: after an apply puts it in the VM's metadata, the boot
script rerun recreates the containers with the folder and the setting at once.

A release that adds a worker scope (the `imports` scope did) is applied after the merge's
`deploy.yml` has released the new image, then the boot script is rerun at once. In the other
order the old image refuses the unknown scope and restarts until the image lands. In between,
the new API starts imports on a queue nothing polls yet; they wait and resume once the apply
lands.

`startup.sh` still mounts the 50 GiB disk at `/mnt/ge-data` until it is removed. Nothing
reads it: on 2026-10-05 it held an 11 GiB bundle cache last changed on 2026-10-03, old
run folders (the three retired `ec2` runs among them), a stale harness registry file and
operator probe scripts. Rows that record a run folder under `/data` (3 `ec2` and 40
`gcpbatch` on 2026-10-05) keep that folder on the disk until it is removed: no container
can reach it, so a purge of those rows deletes their bucket side only, as it does for
every row whose folder is on another machine.

## Generate runner publication trust (2026-10-02)

`uv run python infra/beast/runner_publication_keys.py --directory <protected-key-directory>`
generates an Ed25519 pair once and refuses to replace either existing key file.
The private PEM has mode 0600; its Secret Manager backup is reserved for the
trusted signer. API and worker hosts receive only publication public trust.
Runtime `runner_publication.public_key_file` reads that external public key;
`runner_publication.signing_key_file` belongs only to the builder. The helper
generates keys only; `startup.sh` installs the VM's halves from Secret Manager.

Generate the evaluator's separate admission pair with the same helper and
`--purpose admission`. Its private PEM stays on the evaluation host at
`/etc/ge/runner-admission/runner-admission-private.pem`; the signer receives only
its public PEM from `ge-runner-admission-public` at startup. Configure
`GE_RUNNER_PUBLICATION__ADMISSION_SIGNING_KEY_FILE` on the evaluator and
`GE_RUNNER_PUBLICATION__ADMISSION_PUBLIC_KEY_FILE` on the signer before startup.
Beast's catalog template configures public verification only and keeps the
runner-image queue separate. Follow the full distribution and managed-builder
setup in [runner publications](../../infra/beast/runner-publications.md).
Daily build ceilings are optional signer settings. Existing signer environments
that explicitly set them retain those limits; remove the settings and restart
the signer to disable them. VM trust installation sets no daily build ceiling.

## What the main VM does not run

The VM has no docker worker, so the `POST .../gate` routes and draft image builds answer
409 there; run them on a local stack. Harbor checks (2026-11-11) does run on the VM's deployment:
it picks an allowed lane, gcpbatch, and runs nop, oracle and its analyze, check and lint steps on
the Batch machine (`ui-lab-consoles.md`, "Harbor checks"). Dataset pipelines and image builds run
on beast's orchestrator.

## Runner preparation (2026-10-01)

The control-plane image sets `GE_RUNNER_METADATA=/opt/ge/runner-code/runner-contract.json`.
Before remote launches can prepare their toolchain, deploy the dedicated runner
signer on the existing Temporal VM and configure fresh managed Cloud Build workers for source execution. Publish the immutable build toolchain and provision the staging bucket and restricted service-account permissions described in the [builder setup](../../infra/beast/runner-publications.md). Run
`ge_orchestrator.runner_main` there to serve `RunnerImageWorkflow` on
`GE_TEMPORAL__RUNNER_IMAGE_TASK_QUEUE`. Its systemd service fetches existing signer
trust and uses renewable VM/controller credentials; no production service or
release check may depend on a Mac. See the
[existing-host setup](../../infra/runner-builder/README.md). For runner preparation, the dataset/catalog
queue only stores `RunnerPublicationWorkflow` receipts, and launches read those from Temporal history without its worker. Apply migration
`b95e8a0c7d21` before starting the updated API and worker; it follows runner
publication revision `c81a9e20f601`, whose predecessor is `3b8d5f2a0c6e`.

Local development also uses this production publisher, through a separate
`GE_RUNNER_PUBLICATION__TEMPORAL` connection. Production leaves that override unset
and uses its hosted Temporal connection. Follow the
[local connection and cutover instructions](../../infra/runner-builder/README.md#local-development-uses-the-production-publisher);
do not start a Mac publisher.

## Runner publication verification key (2026-10-01)

API and worker mount
`/etc/ge/runner-publications` read-only; verification reads
`runner-publication-public.pem` there. Dedicated directory mounts make atomic
key-file replacement visible to running containers. Compose refuses a missing
host directory; trust verification refuses a missing PEM.
The file and directory belong to root; container writes cannot replace trust.
The builder's private key stays on the dedicated trusted runner host and never
reaches this VM.
Terraform retains four runner Secret Manager containers even with the VM disabled
and grants the enabled VM access
only to `ge-main-runner-publication-public` and `ge-main-runner-admission-private`.
Their versions are uploaded outside Terraform so private PEMs never enter state.
Before applying the pending Compose metadata, populate these versions using the
[signing setup](../../infra/beast/runner-publications.md#generate-and-distribute-trust).
`startup.sh` stops an existing release watcher before provisioning and leaves
the running containers up. It fetches and parses both Ed25519 PEMs before installing either or
updating Compose and restarting the release watcher. A failed fetch or malformed
PEM preserves the existing files and leaves the watcher stopped. If the admission-key rename fails after publication trust changed, boot restores the prior public key or removes the new first-boot public key. On success it
restarts the watcher only after all boot files are installed. At reboot, its systemd unit waits for `google-startup-scripts.service` and requires the ephemeral `/run/ge-startup-ready` marker. Startup clears the marker before provisioning, restores it after success, and queues the watcher restart without waiting on its own oneshot.

The evaluator worker mounts `/etc/ge/runner-admission` read-only and reads
`runner-admission-private.pem` there, mode 0600.
Its private file and mode-0700 host directory belong to the worker's UID/GID
65532:65532; a root-owned mode-0600 file remains unreadable through the mount.
Follow the single [admission-key procedure](../../infra/beast/runner-publications.md#generate-and-distribute-trust)
to generate that pair once and upload its halves; boot repairs the VM file and
directory ownership. Only worker mounts this directory; the API
shares its trusted VM cloud identity and can retrieve the admission private
secret. Filesystem mounts do not isolate their cloud authority. The independent
catalog host receives no admission private key. The worker uses its key to
authorize a needed image build; no VM process receives the publication private key.

## Search v2 build job

After Terraform creates the builder login and migrations install the ranked
tables and `trial_agent_worked` view, run
`infra/control-plane/scripts/grant_search_v2_build.sql` with psql
as the migrator on the application database. Set the psql variables
`database_name` and `builder_user` from the control-plane outputs
`database_name` and `search_v2_builder_database_user` respectively.
Reapply it for existing logins when switching from the manifest writer.
The script grants read access to the view and revokes direct reads of
`trials.harbor_payload` and `trials.n_output_tokens`. It grants metric and
projection writes, stale mark processing and revision updates.
It revokes manifest insertion and grants `MAINTAIN`
for the metric triggers' lock on `search_v2_index_versions`.

Before Zero publication, run `uv run ge-ingest zero-search-build --full`
against the target database. The CLI reports changed word, facet and
keyed row counts. See [incremental builds](../architectures/catalog-search-index.md#publishing-and-refreshing-search-v2)
for the scope of a rerun without `--full`.

Terraform ignores image changes after bootstrap. After the VM report,
Deploy requests the selected `control_plane` image for the job named in
VM metadata. It skips superseded releases, commits without the module
and missing job or region values. The update is asynchronous and does
not start a build. Before enabling automatic builds, verify that the job
has reconciled to the release digest and the grants are in place.

Leave `GE_SEARCH_V2_BUILD_ENABLED` unset during rollout and across
incompatible image or schema changes. Check the job's observed generation,
successful reconciliation, [runtime permissions](../architectures/gcp-control-plane.md#search-v2-build-job)
and the worker's `GE_WORKER_RUN_EVENTS_SUBSCRIPTION`.
[Rerun the boot script](#3-rerun-the-boot-script) to refresh `release.conf`
from the VM project ID, `ge-search-v2-build-job` and `ge-search-v2-build-region`.
Check that `deploy.env` supplies nonblank `GE_SEARCH_V2_BUILD_PROJECT`,
`GE_SEARCH_V2_BUILD_JOB` and `GE_SEARCH_V2_BUILD_REGION` to both API and worker.

To enable builds, set `GE_SEARCH_V2_BUILD_ENABLED=true` in
`ge-main-control-plane-env` and [refresh the env file](#after-a-merge-that-changes-the-vms-config).
Confirm both containers picked up the change. If a paused worker consumed
the API's first request, signal `ask` once on the deployment's
[Search workflow](../architectures/temporal-orchestration.md) after cutover.
To pause, clear the switch and refresh both processes. Keep the coordinates
until [outstanding executions](worker-loop.md#search-v2-builds) finish or are cancelled.

## Compute usage metering (2026-10-18)

The main VM alone sets `GE_WORKER_USAGE_CLOSE_ENABLED=true`, so its worker's `remote-lane-reconcile` sweep closes finished jobs' open usage attempts at the reconcile interval (300 s default). Cloud Scheduler starts the `ge-billing` Cloud Run job, which imports the billing export and splits it as the runtime account; on an image built from this repository alone the job exits 1 with `this build has no billing pass`. Each release points the job at the control-plane image (`deploy.yml`). Its `GE_WORKER_BILLING_EXPORT_TABLE` comes from `var.billing_export_table`, and `GE_API_BILLING_EXPORT_TABLE` names the same table for the API of a build that closes months; this repository's settings read neither since STA-1061 slice 1.17. The runtime account holds dataset `READER` plus `roles/bigquery.jobUser` for it ([compute usage metering](../architectures/compute-usage-metering.md)). `gcloud run jobs executions list --job ge-billing --region us-east1` shows each pass.

Each release built since the job exists names `billing_job` in its payload, and Deploy points the job at that digest, in its `billing` job right after Migrate and again in `apply` for the release it carries. A rollback past that point names none, so the job keeps the image that can run. Terraform creates the job on a placeholder image and ignores later image changes. Apply before the first release reaches Deploy so that release sets the image; otherwise set it once with `gcloud run jobs update ge-billing --region us-east1 --image <digest> --quiet`, where the digest is the `billing_job` of a successful release whose alembic_head is the database head. Get it with `set -o pipefail && sha="$(GITHUB_REPOSITORY=davidbzyk/general-environments infra/main-vm/last-release.sh schema-sha)" && test -n "$sha" && GITHUB_REPOSITORY=davidbzyk/general-environments infra/main-vm/last-release.sh billing-digest "$sha" | jq -er .billing_job`.

Pass the full `schema-sha` result to `billing-digest`. For a paired migration
it is `<commit>:<release-id>:<heads>`. The lookup uses the newest successful
release that names `billing_job` and records those exact effective heads.
A different pair at the same public commit can have different heads.

For a plain SHA, the commit's own successful release wins if it names
`billing_job`. Otherwise the lookup uses the newest successful release
that names `billing_job` and matches the head recorded for that commit.
The `test` excludes an empty migration identity. With `pipefail` and `jq -er`,
a failed lookup stops the command. If no matching release names `billing_job`,
take no digest and escalate to the owner.

## Provider events (2026-10-30)

The main VM alone sets `GE_GCPBATCH__EVENTS_TOPIC`, `GE_WORKER_BATCH_EVENTS_SUBSCRIPTION`,
`GE_WORKER_RUN_EVENTS_SUBSCRIPTION` and `GE_WORKER_RELAY_EVENTS_SUBSCRIPTION`, the prod-only rows in `deployment_switches.py` whose values
`env.example` shows. Batch jobs publish their state changes to `ge-batch-events`. The plugin and Search v2
jobs' Cloud Run audit entries reach `ge-run-events` through a log sink. The Batch bucket's `jobs/` writes
reach `ge-batch-relay-events` through a Cloud Storage notification (`infra/gcpbatch/relay_events.tf`);
the worker keeps the live-relay objects and wakes open trial streams, so a live preview updates on
each VM write. Without that row a stream updates only on job events. The worker pulls each
deployment's `-prod` subscription as `ge-batch-worker` (`temporal-orchestration.md`).

On a first rollout, apply Terraform in `infra/gcpbatch` and `infra/control-plane/dev`, then add the
rows to `ge-main-control-plane-env` the way the snippet above does (extend its `grep -vE` and
`printf` lists with these four names), then rerun the boot script, so no job names a topic that does not exist yet.
The worker skips subscriptions with empty names. The deployment's remote
reconcile can recover missed Batch and plugin events. Search v2 has a separate
[deadline read](worker-loop.md#search-v2-builds). With the subscriptions set,
`batch event missed` / `cloud run event missed` lines drive the `ge/missed_events` alert.

`GE_WORKER_GATEWAY_CALLS_SUBSCRIPTION` (2026-11-10) is another prod-only row: the `-prod`
subscription in `infra/litellm/gcp`'s `call_records_subscriptions` output, from which the worker
indexes each gateway call record ([platform gateway](../architectures/platform-gateway.md), "Call
records"). Apply `infra/litellm/gcp` first, then add the row and take the env-secret step of "After a
merge that changes the VM's config". Unset, records are still kept in GCS but not indexed.

### Plugin triggers (2026-11-07)

`GE_WORKER_PLUGIN_TRIGGER_PROJECT` is a fifth prod-only row (`deployment_switches.py`, `env.example`): the project whose
`<manifest subscription>-prod` subscription the worker pulls for each plugin that declares a `[trigger]`
(`infra/control-plane/dev/plugin_trigger.tf`; `worker-loop.md`, "Trigger-started runs"). Unset, the worker
consumes no trigger and an event starts nothing. To turn it on, apply that Terraform first so the
subscription and the intake's two Gmail secret grants exist, then add the row to `ge-main-control-plane-env`
the way the snippet above does (extend its `grep -vE` and `printf` lists with the name). A new `ge-main-control-plane-env` version takes the
"Rewrite `/etc/ge/control-plane.env`" step of "After a merge that changes the VM's config": `api`,
`worker`, `score-worker` and `finish-worker` restart, and the API is down until its new container serves;
`web` and the tunnel stay up.

## Alerts (2026-10-18)

Every alert in `infra/control-plane/dev` emails the "GE dev alerts" channel, whose address is `alert_email`, set as `TF_VAR_alert_email` in the owner's root `.env` and in Deploy's secret of that name, so no tfvars file carries it. An apply that omitted it once deleted the channel, so the variable has no default: a plan without it fails instead. The channel is keyed `primary`, so a new address updates it in place; keyed by address, the change failed because GCP refuses to delete a channel its policies still name. The alerts read the `gcplogs` lines of `api`, `worker`, `score-worker` and `finish-worker`, where `ge_core.process_logging` puts the level third (`2026-10-18 23:27:19,768 ERROR [logger] …`). A failed WorkOS identity sync logs `identity sync pass failed` from `worker` (startup sync and `remote-lane-reconcile`'s WorkOS steps), and a failed webhook catch-up logs from `api`.

The sandbox VMs' outbound alarm is in another root and project: [infra/sandboxes](../../infra/sandboxes/README.md#an-alarm-on-what-a-sandbox-vm-sends), which makes none until the secret holding its level is set.

- **GE critical log line**: a CRITICAL line, at most one email per 5 minutes. Expect `worker refused to poll`, `worker crashed` or `worker stalled`. A stall is followed by every thread's stack in the same container's lines; the worker then exits 70 and compose restarts it. A `worker crashed: unexpected connection_lost()` line right after a release came from a dropped listener UNLISTEN or from closing a dropped listener or control-lease connection during shutdown; those failures now log WARNING and terminate a connection whose `close()` fails.
- **GE error log lines**: ERROR lines in a 5-minute window, one incident per service and logger, closed after 30 quiet minutes. Read the lines with `jsonPayload.message=~"^[^ ]+ [^ ]+ ERROR "` on that service.
- **GE organization spend threshold crossed** emails the platform owner when a billing month's total charge first exceeds the configured threshold for an organization. It skips internal and unassigned charges and emails once per month, organization and threshold. The warning comes from a build that keeps the stored usage views; this repository alone logs none. The alert matches the warning's text, whichever module logs it. Search the worker log for `org spend threshold crossed` and the organization ID. The `charged` and `threshold` fields are in cents. The threshold defaults to $100 and is configured by the build that logs the warning, via `GE_WORKER_SPEND_ALERT_USD` in the worker environment or that build's own configuration. Changing the threshold lets the next eligible rebuild alert at the new value.
- **GE failed jobs**: `job failed` WARNING lines, which the session hook in `ge_api/db/session.py` writes once per committed failure, one incident per kind and reason. User-caused reasons (credentials, an inactive owner, environment configuration, and `task_secret_missing`) are left out of the page in `alerting.tf`. `task_secret_missing` means a variable the task needs has no token saved, more than one saved and none the default, or a selected token that cannot be used. The line's error says which, and the fix is in Settings > Credentials, then run the task again. Job lines with a user-caused reason still appear in the logs and the dashboard's job-failures chart; only the page is dropped. The 2026-11-21 firing was one non-retryable agent-stage refusal on the Batch lane for `task_secret_missing`. Each line carries the job id, lane and retryable flag, and since 2026-11-10 ends with `error="..."`, the attempt's stored failure message, scrubbed and quoted after the metric's labels.

  Reason `verifier_not_scored` means the judge could not grade the attempt, so no score was written. The attempt is retryable as it is: retry the grade first. The line's `error="..."` names the cause. The causes seen on 2026-11-13 and 2026-11-14 were the judge CLI failing because its temp folder already existed (`EEXIST` on `mkdir` of its `/tmp/claude-0` folder), a judge backend or model not set for the grader, `rewardkit` exiting with an error, judge output that could not be parsed, and a judge that could not read images. This repository creates no such folder, so the temp-folder collision is in the grader image, outside this repository, and no change here removes it.
  2026-11-14: the alert triage's log search counted nine `verifier_not_scored` lines with the temp-folder cause, from 2026-11-13 01:59Z to 2026-11-14 05:31Z, and the policy reopened at 05:36:48Z the same morning, so one firing does not mean the alert is closed. These counts come from that log search, not from this repository.

  Reason `agent_environment_error` means the agent phase failed with an error that SE does not classify as transient (the four provider errors in `TRANSIENT_AGENT_EXCEPTIONS` in `attempt_outcome.py`), so the attempt is not retried automatically. A multi-step trial also stores it when an agent step failed with one of those transient errors and a grader step failed with a reason that has no automatic retry: `classify_step_failures` keeps the agent phase but replaces its reason, and `error="..."` names only the agent step, followed by `(N steps failed)`. The alert pages on it because `alerting.tf` excludes only five user-caused reasons (credentials, an inactive owner, environment configuration, and `task_secret_missing`), and nothing excludes this one. Read the job's `retryable=` flag on its `job failed` line for whether a retry can help, and its `error="..."` for the cause. Two causes were seen on 2026-11-15, both from the alert triage's log search and not from this repository. The first was an environment start timeout at about 01:10Z, recorded in the closed PR 1900. The second was the agent CLI hitting its provider usage limit from 19:39Z to 19:44Z, with the limit resetting at 20:00 UTC; those lines carried `retryable=True`. The usage-limit error is one of the Harbor API errors that stay `agent_environment_error` without automatic retry, as [run-outcome-classification.md](../architectures/run-outcome-classification.md) describes. This repository does not explain why the environment failed to start. The alert history shows the policy opened and closed several times on 2026-11-14 and 2026-11-15, so one firing does not mean the alert is closed.
- **GE site down** and **GE API not ready**: uptime checks every 60 s on `https://dev.standardenvs.com/health` (the web) and `/health/api` (the web asking the API's `/health/ready` and `/health/temporal` concurrently), alerting after two minutes of failure in two or more regions. When both fail, the tunnel or web is down. When only `/health/api` fails, the API, its database, object storage or Temporal is down or hung: the probe gives up after 8 s, under the check's 10 s timeout, answers 503, and the web log names which. The Temporal probe shares the API's mTLS client and coalesces concurrent checks without retaining results; its health deadline is three seconds. Changing `public_web_host` replaces both checks, and changing one path in `uptime_paths` replaces only that path's check; either way they are `create_before_destroy`, because Monitoring refuses to delete a check an alert policy still names.
- **ge-dev-pg memory above 90%** (2026-10-28): Cloud SQL's `memory/utilization` above 90% for 10 minutes. It replaced the 300-connection alert, which could not fire before memory ran out near 200 backends. See [Memory](#memory).
- **ge-dev-pg CPU above 90%** (2026-11-14): Cloud SQL's `cpu/utilization`, as a 60-second mean, above 90% for 15 minutes. See [CPU](#cpu).
- **ge-dev-pg sessions waiting on locks** (2026-10-28): 10 or more client sessions waiting on a lock for 10 minutes, from Cloud SQL's `backends_in_wait` metric. See [Lock pile-ups](#lock-pile-ups).
- **GE start pass left work undone** (2026-11-20): a worker start pass (`trial records` or `trace metrics`) logged `<pass> refresh {...}` with trials counted under `unavailable` or `failed`, or `<pass> refresh unavailable type=...` when it could not list them, on two or more passes in 24 hours. One outage leaves one such line; a loop leaves one at every worker start. There is one incident per pass, open while the pass keeps repeating: it closes after a day with no such line (its auto-close is a day, as its window is), or up to a day later if Cloud Monitoring counts that day from the end of the window, which its documentation does not state. Read the lines with `jsonPayload.message=~" refresh "` on `finish-worker` (`worker` until 2026-12-24), then the same pass's WARNING lines for the error that refuses each trial.

  From 2026-11-15 to 2026-11-20 every completed pass logged `trial records refresh {'unavailable': 4950}`, at 40 to 70 worker starts a day, each retry read the vault, and nothing paged; the fix is #2442, which marks such a trial refused so later passes skip it, and this alert stays open for `trial records` until that deploys. The trace metrics pass has logged `trace metrics refresh {'unavailable': 1}` at every worker start since 2026-11-10. Its cause is not known, so this alert opens one incident for it when first applied.
- **GE warning flood** (2026-11-20): one service and logger wrote more than 1,000 WARNING lines in an hour, one incident per service and logger. The threshold comes from the busiest hour of each logger from 2026-11-13 to 2026-11-20: `ge_api.services.job_logs` wrote 4,993 (2026-11-20, the trial-records loop above) and `ge_api.db.background` wrote 2,074 (2026-11-16, when it logged 9,213 lines in the day, all `analyze rebuild start ... failed: RPCError: exceeded workflow execution limit for signal events`); every other logger stayed at or under 168. Read the lines with `jsonPayload.message=~"^[^ ]+ [^ ]+ WARNING "` on that service. While the trial-records loop runs, each pass that completes fires this alert for `ge_api.services.job_logs`; the first worker start with #2442 warns once for each trial it marks refused, about 4,950 lines, so expect one last firing then.
- **GE bill line jumped** (2026-11-12): a `ge-billing` pass logged `cost lines jumped n=...`, one line listing each service and SKU whose usage day reached the configured floor and multiple (defaults $1 and 3 times) of its own prior seven-day average, with the day, the cost and the average. Find the change that made the line appear: registry inter-region egress means batch VMs ran outside the registry's region, Cloud NAT data processing means VMs lost their public address, and a KMS or storage line can mean work that repeats. The alert fired at 2026-11-17T12:31:54Z for `2026-11-16 Cloud Key Management Service (KMS) / Cryptographic operations with a software symmetric key $1.03 (7-day avg $0.19)`, the first sign of the trial-records loop, while its text still said nothing was broken. Read the line with `resource.type="cloud_run_job" resource.labels.job_name="ge-billing" textPayload:"cost lines jumped"`. A pass reports only what it made true, so a jump is emailed once per usage day, and a line that ramps up can be emailed for several days (the Spot N2 core and RAM lines, for the 12th, after #1729 made Spot the default). See `okf/architectures/compute-usage-metering.md`, The bill.
- **GE billing pass failed** (2026-11-14): a `ge-billing` execution ended failed, from Cloud Run's `run.googleapis.com/job/completed_execution_count` with `result = "failed"`, which counts both a non-zero exit and the six-hour timeout. See [Billing pass failures](#billing-pass-failures).
- **GE sandbox base bake failed**: a `ge-sandbox-base-bake` execution ended failed, from Cloud Run's `run.googleapis.com/job/completed_execution_count` with `result = "failed"`, which counts both a non-zero exit and the two-hour (`7200s`) timeout. Inspect the execution logs and `sandbox-base/state.json` in the release bucket; the current `sandbox-base` image family stays in place until a later bake promotes.
- **GE sandbox base bake job update failed**: a Cloud Audit `activity` or `system_event` log entry for `ge-sandbox-base-bake` (`Jobs.UpdateJob` or `Jobs.ReplaceJob`) recorded `protoPayload.status.code>0` or `severity>=ERROR`, catching failed job updates that never create an execution (at most one email per 5 minutes).
- **GE Cloud Run error log line**: a Cloud Run service or job logged ERROR or above (`resource.type="cloud_run_revision"` or `"cloud_run_job"`, `severity>=ERROR`), at most one email per 5 minutes. A gateway request failed or a job pass errored.

  The firing on 2026-11-23 (opened 00:26:52Z on revision `ge-litellm-poc-00009-hn4`, from the alert triage's log search, not this repository) came with LiteLLM background-job tracebacks (a Prisma query in the periodic reload, and one ending `httpx.ConnectTimeout` at 00:29:59Z, after the incident opened, so the line that opened it was not identified). That matches the throttled-CPU failure #1892 (2026-11-14) set `cpu_idle = false` on the gateway for, and until 2026-11-30 nothing applied `infra/litellm/gcp`, so the setting went live only through a manual `terraform apply`. Deploy's `gateway` job now applies it with the next merge that changes `infra/litellm/` ([the gateway runbook](platform-gateway-cloud-run.md) section 1); this note does not know whether that has run. Find the revisions receiving traffic with the first command of [the gateway runbook](platform-gateway-cloud-run.md) section 1's "inspect the serving revision" block (it names project `general-envs-poc-20260824`), then read each one's own setting with `gcloud run revisions describe <revision> --project general-envs-poc-20260824 --region us-east1 --format='yaml(metadata.annotations)'` for its `run.googleapis.com/cpu-throttling` annotation, since the service's template can differ from the revisions serving. A revision whose annotation is `true` or missing (Cloud Run's default is request-based billing), or that is still `00009`, needs the apply, and after the apply read the traffic block again so no revision still pinned to an old one keeps serving (if one does, `gcloud run services update-traffic ge-litellm-poc --project general-envs-poc-20260824 --region us-east1 --to-latest` moves all traffic to the newest revision); a revision that logged a traceback with the annotation `false` means the cause is something else, which this note does not explain. The `claude-haiku-5-5` "no healthy deployments" lines in that mail were not found in the logs read and no repository file explains them.

  The reopening on 2026-11-27 (opened 00:35:55Z on the same revision `00009-hn4`, from the alert triage's log search, not this repository) had a different opening line: the only ERROR record in the search window (00:14Z to 00:36Z) was a Cloud Run system line at 00:35:31Z saying the container process got a termination signal, in a clean shutdown that drained no requests, of an autoscaled instance that started at 00:18:15Z. The revision answered only 2xx from 23:31Z to 00:36Z, so an extra instance stopping on scale-in can open this policy with no failed request behind it. The same window held skipped scheduled jobs and Prisma reconnect warnings, which fit the throttled-CPU failure above, but that link comes from timing and is not proven. The apply and the revision check above address that throttling, not this line: the policy matches every ERROR line, so a clean scale-in can open it again after the apply: `alerting.tf` has no rule that sets the system line apart, and its exact text was not read in this repository.

  The firing on 2026-12-13 (opened 02:35:08Z on revision `ge-litellm-poc-00015-k8t`, from the alert triage's log search, not this repository) came from a caller's own saved key, not from a platform fault. Its ERROR records were the tracebacks of three `/v1/messages` calls from 02:35:02Z to 02:35:03Z on the own-key model group `ge-sk-anthropic/claude-haiku-5-5`. Anthropic refused the caller's saved key as an invalid API key, and the gateway answered each call 401 and did not fall back. Apart from those three calls the revision answered only 2xx, with no 5xx. A `ge-sk-` call runs only on the key its owner saved ([One SE key reaches every saved API key](../architectures/platform-gateway.md#one-se-key-reaches-every-saved-api-key-2026-11-10)), so the owner fixes it by replacing or revoking that key in Settings > Credentials. Deleting or blanking its `ge-sk-cred-*` row revokes nothing ([the gateway runbook](platform-gateway-cloud-run.md#6-rotate-or-tear-down) section 6). The policy filter cannot set this case apart today, so `alerting.tf` stays as it is. The ERROR records are traceback records whose searchable text holds neither the `ge-sk-` model group nor the exception class, and the one-line summary that names the group was below ERROR, so no text match can pick out an own key. A wider filter that drops every Anthropic authentication failure would also hide a refused platform key. To tell the cases apart, read the INFO and stdout lines from the same second for the model group: `ge-sk-<provider>/...` means the caller's own key. The same policy opened five times in the day before, on revision `00014-cx5`. The opening at 00:36Z on 2026-12-13 was a Cloud Run system line about an uncaught signal 2; whether that instance stopped cleanly, like the 2026-11-27 scale-in above, was not read. The opening at 22:18Z on 2026-12-12 began with a LiteLLM "credential not found" traceback from a credential update, followed by Anthropic-messages tracebacks of the same shape as this firing. The other three openings were not read.

### Dashboard

`google_monitoring_dashboard.control_plane` in `infra/control-plane/dev/dashboard.tf` is the "GE control plane" page in Cloud Monitoring, under Dashboards. It charts main VM CPU and memory, CPU by process, workflow stalls, job failures by reason, the uptime checks, and Cloud SQL CPU, memory and connections. A new chart is one row in `local.dashboard_charts`.

Since 2026-11-05 a Usage group follows, as SQL rows over Log Analytics: users online, page views and people by area, and the busiest, slowest and 5xx API routes (`okf/architectures/gcp-control-plane.md`, Usage observability). For a question no chart answers, open Logging > Log Analytics on the `_Default` view. Start from a row's `sql` in `dashboard.tf`: its `WITH lines` prefix parses each `api_request` or `page_view` line's JSON into `line`. For example, accounts active in the last 10 minutes are `SELECT DISTINCT JSON_VALUE(line.user) FROM lines WHERE timestamp > TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 10 MINUTE)` after the `api_request` prefix. Names come from Settings > People. A `page_view` line's `user` is the WorkOS user id the web session holds, so join it to `identities.subject` for the internal id; an `api_request` line's `user` is already the internal id. Logs from before the bucket's upgrade (2026-11-05 19:45 UTC) are not in the view. Work in flight and plugin launches are in Settings > Activity in the app, not here.

CPU by process reads the `process_cpu percent=` line that `ge_core.process_logging.start_cpu_line` writes at INFO (its logger opened by `info_line`, so the API's WARNING root keeps it) once a minute in the API and every worker process, where 100 is one full core. Workflow stalls counts Temporal's `Workflow task exceeded` and `workflow didn't yield` lines. The chart rounds up to the top of a 10-point band, so a process at 3% reads about 10 and one at 21% about 30: it separates a pinned process from a quiet one, and the log line holds the exact share.

### Memory

The memory alert means Postgres is close to the point where Cloud SQL kills it, which drops every session on the instance at once: the VM's API and worker, Temporal and Zero. Memory follows the number of backends, about 15 to 25 MB each under production queries; at 8 GiB the 2026-10-27 kill came near 200 backends, and the instance was raised to 13 GiB (`db-custom-2-13312`) the next day. Two shapes reached the limit that week: leaked sessions piling up (see Lock pile-ups), and two bursts on 2026-10-27, at 1:40 and 2:30 PM ET, when the `ge` database went from about 42 to 240 connections for under 20 minutes; `log_connections` is off and most connections carry no `application_name`, so the bursts' source is not known. When it fires, count sessions by `usename`, `client_addr` and `state` in `pg_stat_activity` through the application connector and end leaked holders as below. If memory stays high with no leak, raise `tier` in `dev.auto.tfvars`; the next step, `db-custom-4-16384` (16 GiB), costs about $75 a month more, and a tier change restarts the instance.

### CPU

The CPU alert means Postgres has used nearly both of its cores for 15 minutes, so every query on the instance, the site's included, is slow while the uptime checks keep passing. On 2026-11-14 the `ge-billing` pass's `NOT IN` read held both cores at 100% from 00:34 to 02:15 and from 06:34 to 17:12 UTC (#1869 rewrote it). From 17:15 to 18:00 UTC that day, with the pass gone, the 60-second mean peaked at 76%. In the 7 days before, the mean stayed above 90% for 15 minutes or more twice: 2026-11-09 14:42 to 15:18 UTC and 2026-11-12 19:12 to 19:32 UTC. Neither was traced; the second overlaps two `migrate-database` runs that hung for an hour and were cancelled. When it fires, list the running statements with a read-only query through the application connector, `pg_stat_activity` where `state = 'active'` ordered by `query_start`, with `usename`, `application_name` and `query`: one statement running for many minutes is the usual cause. `pg_cancel_backend(pid)`, guarded on that row's `query_start`, stops the statement and keeps the session; a `ge-billing` statement can be cancelled safely, since its pass fails and the next one starts from the watermark.

### Billing pass failures

The billing alert means a `ge-billing` execution ended failed: its container exited non-zero, or it reached the six-hour timeout, which Cloud Run counts as failed although its task exits 0. `gcloud run jobs executions list --job ge-billing --region us-east1` and the execution's message say which (`The configured timeout was reached` or `The container exited with an error`); read the pass's lines with `resource.type="cloud_run_job" resource.labels.job_name="ge-billing"`. Nothing is lost, since the next pass starts from the import's watermark. A timeout means the pass waited six hours. On 2026-11-14 it waited on a Postgres statement, so read the CPU chart and [CPU](#cpu) first; if CPU was low while the pass ran, the pass was waiting on something else. Look first for its session waiting on the import's advisory lock, which a month close also takes (see [Lock pile-ups](#lock-pile-ups)); if none waits, it may have been the BigQuery export query, which `BillingExport.pages` waits on with no overall deadline. An early exit 1 means the pass raised, and its traceback is in those lines.

A third cause is an early exit 1 whose traceback ends in `database schema mismatch: code=<head> database=<head>` from `ge_worker.schema_gate`, the job's code head behind the database's. The migrate job applies a new migration before Deploy's "Point the billing job at the release" step points the job at the new image, so a scheduled pass that starts in between exits 1 and loses nothing; the next pass runs on the new image once that step has run, and not before. Deploy's `billing` job runs the step as soon as Build finishes, in its own `billing-job-image` group, so it waits for the job `beast`'s one runner is running but not for `apply`'s queued releases (2026-12-03 and 12-04: the step sat in `apply`, behind releases of 6 to 65 minutes, and the 00:30 pass ran an image two migrations behind). Its `last-release.sh schema-sha` exits 75 when a newer migration than this merge's has landed, so an older merge arriving late never sets an older image; the newer merge's own Deploy moves the job. The `billing-job-image` group keeps one waiting run, so when an older merge's run replaces the newer merge's waiting run, the older run defers and the job stays on its old image until the newer merge's `apply` reaches the step. Inside the step both jobs take one host lock (`billing-job-image.lock` under `GE_RELEASE_STATE`, default `~/.local/state/ge`) and read `schema-sha` again before the update: when it exits 75 or names a different migration than the `MIGRATED_SHA` Resolve recorded (public SHA plus release ID and effective heads for a paired migration), the step ends without a write, so a release still running in `apply` never moves the job back after a newer migration landed, and the two jobs never write at once. Both jobs carry `runs-on: [self-hosted, beast]`, and on 2026-12-04 `beast` was the only runner with that label, which runs one job at a time, so the lock matters only if a second runner process on the same host takes the label; a runner on another host would need a lock that spans hosts. A newer release with no migration keeps the same schema, so an older `apply` writing after it leaves the job on code the database accepts until the newer merge's own `apply` repoints it. The `billing` job holds read grants and the OIDC token only, because `apply` alone opens the Deployment. A release's Deploy held back by a pause still runs this step when its schema heads differ, while an owner-dispatched Migrate during a pause leaves Deploy gated off, so the step does not run during the pause.

After unpausing, nothing starts Deploy for that commit; cut a new release of it, or dispatch Migrate while main's tip has no successful release. Its success starts Deploy, which releases the tip, billing step included, only when no successful release is on record, deployable code changed since the last successful release, a first pair or changed hosted inputs need deployment, or the newest attempt did not succeed (`scripts/deploy_decide.py` `pending_decision`). Otherwise Deploy skips the tip and the billing step does not run. Once the tip is released, Migrate skips unchanged migrations, so re-dispatching does nothing. A direct Deploy dispatch cannot do this, because `last-release.sh payload` exits 1 for a commit no release has recorded.

A Deploy whose `billing` job or `apply` job fails before that step skips it, and the job stays on its old image until a rerun or a later release reaches that step; one that fails after it has already moved the job leaves the new image. A rollback (`workflow_dispatch`) has no Build, so only `apply` points the job. A release whose payload or VM metadata names no billing job keeps the old image; the step reads that metadata on each run, so once `ge-billing-job` is restored, a rerun updates the image only when the release has deployable changes since the latest successful release or its newest attempt did not succeed. A rerun of an older commit that a newer release or attempt already carries skips the billing step; set the image by hand with the `gcloud run jobs update ge-billing` command in [Compute usage metering](#compute-usage-metering-2026-10-18) instead.

The 2026-11-23T00:31Z pass is the example, as the triage run read it from the pass's logs: its image head was 0fe4b2a49b67 and the database head 541e119e77a0, from #2591 merged at 23:59Z; the alert opened at 00:35Z and the pass exited after about 4 seconds. To confirm, read the pass's lines with the filter above and find that `database schema mismatch` line. If later passes still fail with the code head behind the database head, Deploy's billing step did not run, failed, or kept the image, so check that Deploy's billing step ran and what it warned, then rerun Deploy if that step failed, or if Deploy failed before it, and neither the latest successful release nor a newer attempt already carries the commit; otherwise set the image by hand as in [Compute usage metering](#compute-usage-metering-2026-10-18).

On 2026-11-14 `ge-billing-cvtzm` and `ge-billing-wkfmt` timed out and `ge-billing-flcc4` exited 1 after 4 h 40 m, and no alert fired. In the week before, one other pass failed (`ge-billing-6qfxr`, 2026-11-12, exit 1 after 18 s).

### Lock pile-ups

The lock-wait alert means sessions are queued behind a lock holder. In the 72 hours before it was added it would have fired three times, for runs of 88 to 200 minutes with 58 to 126 waiters. Two were sessions leaked by the cause below: the 2026-10-27 stall, found only through the Zero slot's WAL alert, and a pile-up of timed-out `job_finish` attempts from a local worker that same evening, which ended at 11:33 PM ET when Cloud SQL killed Postgres for running out of memory and the instance restarted. The third, from 2:05 PM ET on 2026-10-26, was not traced. Find the holder with a read-only query through the application connector: `pg_blocking_pids(pid)` in `pg_stat_activity` names who blocks whom, and a holder that is `idle in transaction` with an old `state_change` is a leaked session.

After the waiters have timed out, the live query is gone; Cloud SQL's log then carries `LOG: process ... still waiting ...` and `DETAIL: Process holding the lock: <pid>` after `deadlock_timeout` (1 s). A bare pid names the holder only when other log lines carry its user or statement.

The cause found on 2026-10-27: asyncpg cannot deliver a cancel through the Cloud SQL connector, because its cancel request uses STARTTLS while the connector speaks direct TLS on port 3307, and the proxy drops it. After that failure asyncpg marks the connection closed without closing its socket, so a statement cancelled by a timeout kept running and its transaction stayed open, holding its locks until the client process exited. `get_engine` (`ge_api/db/session.py`) now records each pooled connection's backend and terminates it whenever the pool drops that connection, logging `ended the backend of a dropped database connection pid=<pid>`. The same listener drops our end of the connection first (`terminate()`, STA-1547). Without that, where a cancel does reach the server (a plain Postgres, not the connector), asyncpg's own close waits without a limit for the answer, a backend ended in the meantime never sends one, and a request cancelled inside a statement could stay open until it was cancelled again. That was found on a local Postgres on 2026-12-24; with a cancel made to fail as through the connector no request hung, so by that test the live site does not have it. Real Cloud SQL was not tried. At shutdown, `dispose_engine` waits for one snapshot of the current event loop's pending backend ends before disposing the pool and closing the connector; cancellation still runs both closes. It does not wait for ends added meanwhile or set its own timeout: the container's stop grace period bounds a stuck shutdown (150 s for the worker, score-worker and finish-worker in `infra/main-vm/compose.yaml`, STA-462). Cloud SQL's `idle_in_transaction_session_timeout` (10 minutes) ends a session left idle inside a transaction, but not one still running a statement or waiting on a lock, and migrations give up a lock after 2 seconds ([approved migrations](approved-database-migrations.md)).

A connection can also be lost on our side (STA-1552). Each API and worker process has 15 places for connections, and a reader who leaves a live page is cancelled again at every step of the clean-up. With SQLAlchemy 2.0.52, when that happened while the pool was testing or replacing a connection, its place stayed taken until Python's next garbage collection, which logs `The garbage collector is trying to clean up non-checked-in connection`, or, during a replacement, until the process restarted. A process with all 15 places gone answers every database request with a pool timeout. SQLAlchemy 2.0.58 gives the place back; `services/api/tests/test_left_connections.py` fails on 2.0.52.

Since that version a left request also waits for its session to close. If the database answers nothing at all while the request is between two statements, the request stays until the database answers or the socket fails. On 2.0.52 it ended at once, but its place stayed taken all the same (both still so after 25 s against a scratch database that had stopped answering).

A long-held lock can also come from a reader rather than a leak. From 09:07 to 09:26 UTC on 2026-11-15, migrate run 43697706906 needed `job_submissions` while a local `ge-ingest score-projection-check` held one read-only transaction open for about 30.5 minutes. Each 30-second migration lock wait queued every later read of that table behind it, and the run retried after 5 seconds, so the site stalled for most of those 19 minutes. Three changes followed:

- Migrations now wait 2 seconds per lock, so a read queued behind a migration's pending lock waits at most that long. Once the migration has the lock, reads wait until its transaction ends, which takes as long as its DDL runs.
- Retries back off to once a minute.
- Each lost attempt prints the oldest other transaction holding a lock on a non-catalog table in the migrate log: pid, user, application, client address, state, age and table names. Query text is left out.

`score-projection-check` now reads one family per transaction.

The alert can also fire with no leaked session shown. On 2026-11-12 it opened at 19:58 UTC and closed at 20:06 UTC with mostly advisory-lock waiters (peak 13), beside `transactionid` (5) and `tuple` (8) waiters. The 14 `ended the backend` lines between 19:49 and 19:59 UTC show the cleanup ending dropped connections' backends; they do not name the lock holder, and no `pg_stat_activity` read was taken during the incident, so a leak is neither shown nor ruled out. The likely source is the Analyze board's group advisory lock, which the removed `AnalyzeBoardFollowWorkflow` and the whole rebuild both took (24% of statement time spent waiting on it in a six-hour Query Insights window that day, not shown to cover the incident; `okf/architectures/analyze-board.md`, Stored inputs, and a trial scored in a run still going). #1811 removed that workflow after the incident, so the incident ran on the old code, and whether the lock waits are gone is unmeasured until a day of production has passed. If the alert fires again, read `pg_blocking_pids` first: a holder `idle in transaction` with an old `state_change` is a leak, and one `active` on a rebuild is the board lock.

To clear a stall by hand, terminate only the root holder, guarded on its `backend_start` or `xact_start` so a reused pid is never hit, and never drop a replication slot. A process connected to the shared database from a Mac (a local `mise run worker`) holds its sessions until it exits; stopping it closes them all. A CLI command that reads many families, jobs or trials in one transaction holds its tables for that transaction's whole length.

Changing the recipient means updating `TF_VAR_alert_email` in both the root `.env` and the Deploy secret of the same name, then an apply. None of this changes VM metadata, so an apply of `alerting.tf` needs no boot-script rerun.

The `NEXT_PUBLIC_GE_ZERO_URL` repository variable supplies the optional Zero endpoint to automatic web-image builds and Deploy recovery builds. Keep it absent until pilot runtime acceptance; changing this compiled value requires a fresh image version. The Zero runbook records activation and rollback.

## Sandbox settings from Terraform

The API and worker receive thirteen `GE_SANDBOX_*` settings from `infra/sandboxes` outputs through `infra/control-plane/dev` remote state, main VM metadata, `/etc/ge/release.conf`, `/opt/ge/deploy.env`, and `infra/main-vm/compose.yaml` (keys with no value, so unset or empty settings stay absent in the container rather than `""`). Two of them name the `prod` subscriptions to sandbox VM events (`GE_SANDBOX_EVENTS_SUBSCRIPTION`) and build log lines (`GE_SANDBOX_BUILD_LOGS_SUBSCRIPTION`), for a worker to read as the launcher account (no code in this repository reads them yet), whose tokens the API's service account may mint (`infra/sandboxes/accounts.tf`, where `local.api_member` from `var.api_service_account` is granted); `infra/sandboxes` grants that account `roles/pubsub.subscriber` on both. `sandbox_settings_enabled` defaults to `false` in `infra/control-plane/dev/variables.tf`, keeping remote state unread and every `ge-sandbox-*` metadata key absent until switched on. Because `infra/terraform-roots.toml` applies `infra/control-plane/dev` before `infra/sandboxes`, a new or changed `infra/sandboxes` output reaches the main VM's metadata on the next Deploy run after `infra/sandboxes` applies.

The launcher has no `serviceUsageConsumer` grant; [Google's quota-project rules](https://docs.cloud.google.com/docs/quotas/set-quota-project) charge its pulls to its own project, and if a pull is refused for `serviceusage.services.use`, grant `roles/serviceusage.serviceUsageConsumer` on the sandbox project to `local.launcher_member` in `infra/sandboxes/accounts.tf`.

After the sandboxes root exports `sandbox_bake_events_subscription`, the next
control-plane apply adds `ge-sandbox-bake-events-subscription` to the main VM's
metadata, and once all six required bake outputs (`sandbox_project_id`,
`vms_subnetwork`, `outputs_bucket`, `ssh_ca_key_version`, `environment_name`,
`sandbox_bake_events_subscription`) are present it also provisions
`ge-sandbox-base-bake` and adds `ge-sandbox-bake-job` and
`ge-sandbox-bake-region` to main VM metadata. Check for those keys in step 2.

The switch is `sandbox_settings_enabled = true` in `infra/control-plane/dev/dev.auto.tfvars`. To bring the values onto the main VM, in order:

1. Deploy applies `infra/sandboxes` (including `environment_name`, the two subscription outputs, and any gateway outputs when enabled). Check with `terraform -chdir=infra/sandboxes output -json` that the expected values are present and non-empty.
2. The next Deploy run after step 1 applies the metadata, because Deploy applies `infra/control-plane/dev` before `infra/sandboxes`. Check with `gcloud compute instances describe ge-dev-main --zone us-east1-b --format=json | jq '.metadata.items[] | select(.key | startswith("ge-sandbox-"))'` that the non-empty `ge-sandbox-*` keys appear and empty outputs (such as unset gateway outputs) are absent.
3. Rerun the main VM startup script over IAP SSH so `/etc/ge/release.conf` picks up the new metadata: `gcloud compute ssh ge-dev-main --zone us-east1-b --tunnel-through-iap --command 'sudo google_metadata_script_runner startup'`. Check with `sudo grep '^GE_SANDBOX_' /etc/ge/release.conf` that only the non-empty keys are listed, both subscriptions among them.
4. Trigger a release (or wait for the next release) so `ge-release.sh` refreshes `/opt/ge/deploy.env` and recreates `api` and `worker`. Check with `sudo grep '^GE_SANDBOX_' /opt/ge/deploy.env` and `docker inspect` (or `docker exec <api|worker> env | grep '^GE_SANDBOX_'`) that only the configured keys are present and `score-worker`, `finish-worker`, and `web` have none. No code in this repository reads the two subscriptions yet.

### Sandbox host image bakes

Check Deploy's `sandbox-base` summary separately from the app release. A public-only
selection, missing job or region metadata, or a hosted revision predating the
controller skips the bake. For a paired release, compare the recipe tree, shell
digest, SSH CA key version and baker version against the
[confirmed inputs](../adrs/adr-0090-sandboxes.md#release-placement).

- `accepted` means Cloud Run accepted the update. Use the operation and dispatch ID
  to check execution logs and the two bake alerts above.
- Cloud Run can report the `linux/amd64` child digest of the pinned control-plane
  index. For an otherwise confirmed result, Deploy reads the pinned index from
  Artifact Registry to verify that child. If it cannot verify the image, the
  result cannot populate the deployer's confirmed-input cache.
- `busy` or `queued` leaves the active execution running. Deploy clears the shared
  request when it queues a replacement. For `ambiguous`, inspect the job's latest
  execution and journal owner before retrying.
- Rollback clears pending intent without starting or cancelling a bake. The Deploy
  run number holds back earlier automatic runs, and the release watermark holds
  back older or equal selections. Clearing `desired` fences new promotion work.
  Check the image family separately for a promotion already in flight.

### Sandbox gateway rollouts

Deploy replaces a gateway when its image or startup hash differs from the last
successful `sandbox-gateway-release` Deployment. Its payload records `image` and
`startup_hash`. The first comparison against a legacy payload with no hash triggers
one replacement if an image and startup inputs are available.

- On `workflow_run`, the job skips releases superseded by the main application or a
  successful gateway rollout. If the selected payload omits `sandbox_gateway`, a
  startup change reuses the last successful gateway image. Without either image
  the job skips replacement. A scheduled run checks both inputs in `pending` so
  an unchanged gateway can skip opening the production environment on an idle tick.
- A `workflow_dispatch` rollback can run during a pause. It uses the image from
  `pending.rollback` and skips the gateway if that payload omits the image.
  Terraform does not roll back. The hash uses the latest successful Terraform
  revision on rollback and the selected infrastructure revision on automatic runs.

The hash covers separate SHA-256 digests of `infra/sandboxes/gateway-startup.sh`
and `gateway.tf` and identifies the template by override name, managed name digest
or absence. After an empty plan or verified apply of `infra/sandboxes`, Deploy
records the SHA-256 of a nonempty `gateway_instance_template` name as
`gateway-template=<digest>` on the successful `terraform-release` status.
An `inactive` status above that success preserves the selection.

The `sandbox-gateway` job follows `apply` and `terraform` in concurrency group
`sandbox-gateway-apply` and signs in as the release deployer account.
For a replacement, the job runs `scripts/deploy_sandbox_gateway.py`, which creates a `se-gateway-` VM from the template, grants the deployer `roles/compute.osAdminLogin` on that VM, reads its internal IP, waits until `/healthz` on the VM itself returns `200`, requires HTTP `407` for a deliberately invalid Basic login through the local proxy (`--proxy-port`, default `8444`), verifies the VM's metadata Google ID token passes `POST {audience}/api/internal/sandbox-gateway/access-changes` with `[]` returning `200 []`, verifies `POST http://127.0.0.1:8443/v1/boot` with an invalid sandbox token returns `401`, then adds the VM to the zone's unmanaged instance group and waits on `/admin/wait-healthy` (which waits for the load balancer's own probes) within one shared deadline. A failure before joining deletes only the new VM without touching the group; a failure after joining removes it from the group and deletes only the new VM, leaving DNS and older gateways untouched. After those checks pass, it updates the private `A` record and reads it back to confirm the new VM's internal IP. If the DNS update or readback fails, it re-reads the record once: if the record holds the new IP, cutover continues to retiring older gateways; if it holds another IP, the new VM is removed from the group and deleted; if the record cannot be read, nothing is deleted and the error names the VM and record to inspect. It then sends `SIGUSR1` (via `sudo -n docker kill`) to older running `sandbox-gateway` containers and deletes older terminated VMs.

`infra/sandboxes/identity.auto.tfvars` sets `gateway_enabled = true`, `gateway_domain = "sandboxes.standardenvs.com"` and `gateway_audience = "https://dev.standardenvs.com"`. To roll out the gateway, in order:

1. Let Deploy apply `infra/sandboxes`. It creates the load balancer, address, certificate resources, private DNS zone, instance template and empty group, and the `gateway_*` outputs. The `sandbox-gateway` job stays skipped while `SANDBOX_GATEWAY_PROJECT` is unset, so no gateway VM starts. Check `terraform -chdir=infra/sandboxes output -json` shows the gateway outputs.
2. Point the DNS-only public `A` record for `gateway_domain` at `gateway_public_address`; Certificate Manager load balancer authorization issues the certificate once the name points there.
3. Run the one-time subshell in [`infra/sandboxes/README.md`](../../infra/sandboxes/README.md#proxy-certificate-authority) once with the app project to add version 1 of `ge-sandbox-proxy-ca`; the gateway refuses to start until the secret has a readable version.
4. Let the next Deploy apply the gateway outputs to the main VM's metadata, because Deploy applies `infra/control-plane/dev` before `infra/sandboxes`.
5. Check `GE_API_WEB_ORIGIN` in `ge-main-control-plane-env` is `https://dev.standardenvs.com`.
6. Rerun the main VM startup script over IAP SSH (above) so `/etc/ge/release.conf` takes the metadata; check `sudo grep '^GE_SANDBOX_' /etc/ge/release.conf` includes `GE_SANDBOX_GATEWAY_AUDIENCE` and `GE_SANDBOX_GATEWAY_ACCOUNT`.
7. Let the next release refresh `/opt/ge/deploy.env` and recreate `api` and `worker` with the metadata settings.
8. Configure `SANDBOX_GATEWAY_ZONE`, `SANDBOX_GATEWAY_GROUP`, `SANDBOX_GATEWAY_DNS_ZONE`, `SANDBOX_GATEWAY_DNS_NAME`, `SANDBOX_GATEWAY_REPOSITORY`, and `SANDBOX_GATEWAY_AUDIENCE` as `production` environment variables, then set `SANDBOX_GATEWAY_PROJECT` as a **repository** variable (matching `DEPLOY_PAUSED`) **last**, because `pending` declares no environment and job-level `if:` runs before `production` environment variables load.
9. The next Deploy rolls out the first gateway VM through the job above.

Set the optional `SANDBOX_GATEWAY_TEMPLATE` as a **repository** variable.
Move any production-only override there before rollout. The `pending` job reads
it outside the environment and passes it to the deploy job as `--template`.
Setting, changing or removing the override changes the next comparison.

Without an override, the job passes the managed name digest from the same
Terraform status used for the hash as `--template-digest`. If no listed
`se-gateway-` template matches, the rollout fails before VM creation. With
neither selector, as on a legacy status without a digest, the script uses the
newest matching template.

Before rolling back to an image without core and proxy roles, set
`SANDBOX_GATEWAY_TEMPLATE` to a compatible pre-split template. Verify it still
exists or restore it, and verify the deployer has access. Terraform replaces
the managed template and scopes its use grant to the managed name.
Remove the override when returning to a dual-role image.

With `gateway_enabled = true`, the deployer can read and change IAM policies on `se-gateway-` instances in the sandbox project. Deploy passes `GCP_DEPLOYER_SERVICE_ACCOUNT` as `--deployer-account`. The script leaves the VM's OS Admin Login grant in place so the deployer can signal the gateway during a later rollout.

The deployer's `roles/iap.tunnelResourceAccessor` grant covers `TunnelInstance` port 22 only. On the sandbox network, `admin-ssh-to-gateway` admits IAP SSH only to VMs tagged `sandbox-gateway`. The `gateway-to-sandbox-ssh` rule allows SSH from the gateway subnet to VMs tagged `sandbox`.

For manual recovery, run `scripts/deploy_sandbox_gateway.py` with `--deployer-account` set to the deployer service account email and the image digest from the last successful `sandbox-gateway-release` Deployment. Every `gcloud compute ssh` call passes `--account=<deployer_account>`, so manual recovery needs credentials for that account (or `CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE`, `CLOUDSDK_AUTH_ACCESS_TOKEN`, or `CLOUDSDK_AUTH_ACCESS_TOKEN_FILE`). The `sandbox-gateway-apply` concurrency group serializes workflow runs only; it does not lock out a local operator. Before running the script by hand, pause releases (`DEPLOY_PAUSED=true`) and confirm no `Deploy` run's `sandbox-gateway` job is queued or in progress.
