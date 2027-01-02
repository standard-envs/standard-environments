---
type: architecture
title: "Architecture: GCP Control Plane"
description: "Host GE state and services on GCP without coupling the application database to LiteLLM or a developer laptop."
resource: "infra/control-plane/README.md"
tags:
  - architecture
  - gcp
  - cloud-sql
  - control-plane
  - database
timestamp: "2026-10-12T11:52:41.357069+00:00"
status: draft
sources:
  - resource: "infra/control-plane/modules/cloud-sql/main.tf"
  - resource: "infra/control-plane/dev/github_migrations.tf"
  - resource: "infra/control-plane/dev/db_dumps.tf"
  - resource: "infra/control-plane/dev/developers.tf"
  - resource: "infra/control-plane/dev/plugin_run.tf"
  - resource: "infra/control-plane/dev/plugin_trigger.tf"
  - resource: "infra/control-plane/dev/alert_triage.tf"
  - resource: "infra/control-plane/dev/cas_bucket.tf"
  - resource: "infra/control-plane/dev/workflow_traces.tf"
  - resource: "infra/refinement/main.tf"
  - resource: "infra/sandboxes/events.tf"
  - resource: "infra/sandboxes/build_events.tf"
  - resource: ".github/workflows/migrate-database.yml"
  - resource: "infra/control-plane/scripts/migrate_ge_database.sh"
  - resource: "okf/runbooks/cloud-sql-database-cutover.md"
covers:
  - "infra/control-plane/**"
  - "infra/refinement/**"
  - "infra/sandboxes/**"
  - "services/api/src/ge_api/performance.py"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/serve.py"
  - "services/api/src/ge_api/deps.py"
  - "services/api/src/ge_api/db/tables/tasks.py"
  - "services/api/migrations/versions/20261011_task_listing_indexes.py"
  - "web/src/lib/api-transport.ts"
  - "services/api/src/ge_api/routers/activity.py"
  - "services/api/src/ge_api/services/activity.py"
  - "web/src/data/page-views-client.ts"
  - "web/src/app/api/usage/page-views/route.ts"
  - "web/src/app/api/usage/page-reads/route.ts"
  - "web/src/lib/page-reads.json"
  - "web/src/lib/page-reads.ts"
  - "web/src/lib/page-label.ts"
  - "web/src/lib/usage-viewer.ts"
  - "web/src/data/activity-client.ts"
  - "web/src/data/activity-hooks.ts"
  - "web/src/app/(app)/settings/activity.tsx"
verified:
  - by: "claude/deploy-plugin-job"
    at: "2026-10-12T11:30:00Z"
    details: "Deployer reads VM metadata (2026-10-12): the release paragraph says the deployer also reads the VM's metadata for the plugin job's name and region."
    method: "Read the sentence against deployer.tf (compute.instances.get beside getGuestAttributes) and deploy.yml; main_vm.tftest.hcl deployer_contract red then green. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:30:00Z"
    details: "Attestation only (upload sessions, 2026-10-11): main.py mounts the uploads router; nothing this note describes changed."
    method: "Read the main.py diff: one include_router line. The upload paths' storage behaviour is in content-addressed-storage.md."
    status: pass
  - by: "claude/plugin-run-settings"
    at: "2026-10-12T10:50:00Z"
    details: "Deployer image read (2026-10-12): the plugin_run.tf paragraph adds that the deployer reads the ge repository, which Deploy's job update needs."
    method: "Read the sentence against plugin_run.tf deployer_reads_images and plugin_run.tftest.hcl (red then green); the 2026-10-12 Deploy of da35825dd failed with ge-dev-deployer denied artifactregistry.repositories.downloadArtifacts on ReplaceJob (audit log). The rest of the note was not re-read."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:34:30Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): main.py registers one more exception handler (TaskStorageUnreachable to 503); this note describes no API handlers. Earlier: Task deletion (2026-10-12): attestation only. main.py mounts one more router (task_deletion); this note's claims about the API process do not name routers. Earlier: Run again (2026-10-11): attestation only. main.py mounts one more router (run_group_reruns); this note's claims about the API process do not name routers. Earlier: Attestation only (GitHub callback per origin, 2026-10-11): deps.py adds GithubCallback, the query type both GitHub sign-in starts take; this note describes no API dependency or route. Earlier: Attestation only (prompt workspaces, 2026-10-11): main.py registers one more router, prompt_workspaces; this note describes no router list. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the migration environment is described as a branch policy with no required reviewers, the owner actor and workflow limits being the boundary; the rollout paragraph says the hosted app runs on the main VM; the identity paragraph says local applications connect in-process, the proxy tasks are the operator's, and links CONTRIBUTING.md. PR 604's backup and connector rewordings were not taken: main's later text stands. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; the copy check's scratch folder and the two shell tests' scratch root moved out of the OS temp folder, and no claim in this note names them. Earlier: No host state (2026-10-05): the VM paragraph says no container binds the scratch disk and names the tmpfs scratch folder. Earlier: EC2 lane retired (2026-10-05): the main VM paragraph says the token-creator grant on ge-registry-puller left with the lane. Earlier: Local backups (2026-10-04): the backups paragraph says nightly dumps are kept on the operator's Mac as the read-only ge-dev-db-dump account; db_dumps.tf now holds only that identity, its SQL user and the operator's Token Creator grant (no bucket, job or db_dump_image variable). Earlier: Billing export dataset (2026-10-04): billing_export.tf keeps the dataset (US, deletion_policy PREVENT plus prevent_destroy) with an authoritative access list (projectOwners and the Cloud Billing export SA, both OWNER as Google grants it); bigquery API row in required_apis."
    method: "Searched the body for exception handler, 503 and main.py; no passage names the API's handlers. Earlier: Searched the note for router, main.py and include_router (task deletion router, 2026-10-12): no passage names the API's routers; not otherwise re-read. Earlier: Searched the note for router and main.py; not otherwise re-read. Earlier: Searched the body for callback, github/start, pull-request/start, redirect_uri and authorize: the matches are Cloud SQL IAM wording, and no passage describes these routes. Earlier: Searched the body for main.py, router and include_router: no passage names the API's routers. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the three changed passages against gh api repos/davidbzyk/general-environments/environments (database-migration-dev: custom branch policy, no required reviewers), .github/workflows/migrate-database.yml (actor id, main ref, dispatch or workflow_run, the environment), services/api/src/ge_api/db/cloud_sql.py and mise.toml's control-plane:db:proxy task. The rest of the body was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tmp, mktemp, verify and socket: no passage describes those paths. Earlier: No host state (2026-10-05): read against infra/main-vm/compose.yaml and infra/control-plane/dev/main_vm.tf (the disk is still declared and attached). Earlier: EC2 lane retired (2026-10-05): read against infra/control-plane/dev/main_vm.tf, which no longer declares main_vm_mints_registry_pulls. Earlier: Read against infra/control-plane/dev/db_dumps.tf, variables.tf (db_dump_image removed, alert_email kept for the main VM channel) and tests/db_dumps.tftest.hcl; terraform test 12 passed; live plan 1 add, 2 destroy. Earlier: Read against billing_export.tf, main.tf required_apis and Google's export setup page (the export SA is added as a dataset owner); tests/billing_export.tftest.hcl red then green for dataset, deletion_policy and access list; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green for the dataset, deletion_policy and access list; live project IAM shows the compute SA with roles/editor; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green (dataset, then deletion_policy); terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: Renewal (2026-10-04): read every section against infra/control-plane/modules/cloud-sql (main.tf, variables.tf), dev/main.tf, dev.auto.tfvars, versions.tf, github_migrations.tf, main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server, .github/workflows/migrate-database.yml, services/api settings.py and db/session.py, and mise.toml. Confirmed PostgreSQL 18, db-custom-2-8192, 20 GiB SSD with autoresize, ZONAL, 7-day PITR, connector enforcement, IAM authentication, pool 10 plus overflow 5, the OIDC condition's eight clauses, cancel-in-progress false, e2-small Temporal VM, and the main VM's machine type, image, subnet, egress address, 50 GiB scratch disk, roles, deployer bucket and 300-connection alert. A review found that first pass had skipped three named sources; they were then read: the Migration boundary section against infra/control-plane/scripts/migrate_ge_database.sh, database_target.sh and verify_database_copy.sh (other-session refusal, read-only fence with CONNECTION LIMIT 0, rollback snapshot before the source dump, one-transaction restore, alembic upgrade head, verifier, runtime grants only after it, ownership preflight), the nightly-dump clause against dev/db_dumps.tf (own bucket, no lifecycle rule, force_destroy false, create-only writer), and the linked cutover runbook in full. The dated history paragraphs (2026-09-05 and 2026-09-20) were not re-run. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green; terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: OKF sweep (2026-10-02): read the main VM alert sentence against infra/control-plane/dev/variables.tf and main.tf (alert_email, notification channel), and the local PostgreSQL passage against the same note's retired-database paragraph. Earlier: Stale-claim repair (2026-10-02): read the connector paragraph and the 2026-09-05 transfer note against db/cloud_sql.py (no ip_type, default public IP), db/session.py and infra/main-vm/compose.yaml. Earlier: AWS Batch retired (2026-10-02): read the Main VM paragraph against main_vm.tf and tests/main_vm.tftest.hcl (reads set: env-control-plane, env-web, tunnel, temporal-ca, temporal-main-api, temporal-main-worker); terraform test 16 passed. Earlier (same day, U6): the pin sentence re-read. Earlier: Main VM static egress (2026-10-02, U8): read against main_vm.tf (google_compute_address.main_vm_egress, access_config nat_ip on the VM), network_app.tf (router and NAT removed; iap-ssh the only ingress rule), outputs.tf main_vm_egress_ip; control-plane terraform test 16 passed; a read-only plan against live state shows 1 add, 1 in-place update (access_config only), 2 destroys (router, NAT). Earlier: Terraform 1.16.4 pin (2026-10-01): one sentence on the core pin, read against the required_version lines, mise.toml, mise.lock and the Makefile. Earlier: In-process Cloud SQL (2026-09-30): the rollout paragraph no longer lists laptop proxy supervision as open, since local services connect through the Cloud SQL Python Connector (cutover runbook section 5); re-read against db/session.py and db/cloud_sql.py. Earlier: Parity switches (2026-09-30): the Main VM paragraph now names the AWS worker key secret and the registry puller grant; read against main_vm.tf; main_vm tftest 7 runs pass (not applied). Earlier: Cutover (2026-09-29): dev.auto.tfvars enables the main VM (applied: 33 resources, then the quota grant); read against main_vm.tf and the live plan (no changes from the branch); main_vm tftest 9 passed. Earlier: Deploy every merge (2026-09-29): the migration paragraph now says the workflow runs after each main merge's Build images run (or an owner dispatch making the same decision) and names the workflow_run event, replacing the CI-completion wording stale since PR 527; re-read against migrate-database.yml and github_migrations.tf, which needed no change. Earlier: PR 525 Codex round (2026-09-28): monitoring and Cloud KMS joined required_apis (moved blocks keep the enabled APIs; the live plan shows two moves and no changes), the alert gains an optional email channel, and the operator gets objectUser on the release bucket and the deployer role on the instance; terraform test 7 runs pass. Earlier: PR 525 review, release pointer (2026-09-28): the deployer's custom role is now compute.instances.getGuestAttributes alone plus objectUser on the new release bucket, read against deployer.tf, main_vm.tf and tests/main_vm.tftest.hcl (4 runs pass); terraform plan against live state shows no changes with the VM off. Earlier: Main VM layer 2 (2026-09-28): the Hosted dev VM section is replaced by Main VM, read against main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server (allowed_client_cidrs) and tests/main_vm.tftest.hcl; terraform test (5 runs) passes; the network, peering and vault resources are applied, the VM is not. Earlier: Invite friends (2026-09-25): read against hosted_vm.tf, variables.tf, outputs.tf and tests/hosted_vm.tftest.hcl; terraform validate and test (3 runs) pass; nothing applied. Earlier: 2026-09-20 (PR 444): recorded that the local source's CONNECTION LIMIT 0 fence had lapsed (read datconnlimit -1 on the dev host), what was verified and done about it, and that the application no longer has a default database; the fence and the rename were checked with psql on the dev host, not inferred. Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Existing-storage compatibility: 213 focused API tests passed, including default-store imports, legacy namespace-free replay, original retention and unchanged display filtering. No cloud deployment, infrastructure apply or database migration performed. Prior attestation: provider-schema validation, mocked plan assertions, guard tests, and disposable PostgreSQL 18 transfer/rollback Earlier: Terraform through mise (2026-10-02): re-read the Decision section's pin sentence against mise.toml and mise.lock (1.16.4, both platform URLs name 1.16.4); no text change needed."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T03:59:31Z"
    details: "Task deletion (2026-10-12): attestation only. main.py mounts one more router (task_deletion); this note's claims about the API process do not name routers. Earlier: Run again (2026-10-11): attestation only. main.py mounts one more router (run_group_reruns); this note's claims about the API process do not name routers. Earlier: Attestation only (GitHub callback per origin, 2026-10-11): deps.py adds GithubCallback, the query type both GitHub sign-in starts take; this note describes no API dependency or route. Earlier: Attestation only (prompt workspaces, 2026-10-11): main.py registers one more router, prompt_workspaces; this note describes no router list. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the migration environment is described as a branch policy with no required reviewers, the owner actor and workflow limits being the boundary; the rollout paragraph says the hosted app runs on the main VM; the identity paragraph says local applications connect in-process, the proxy tasks are the operator's, and links CONTRIBUTING.md. PR 604's backup and connector rewordings were not taken: main's later text stands. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; the copy check's scratch folder and the two shell tests' scratch root moved out of the OS temp folder, and no claim in this note names them. Earlier: No host state (2026-10-05): the VM paragraph says no container binds the scratch disk and names the tmpfs scratch folder. Earlier: EC2 lane retired (2026-10-05): the main VM paragraph says the token-creator grant on ge-registry-puller left with the lane. Earlier: Local backups (2026-10-04): the backups paragraph says nightly dumps are kept on the operator's Mac as the read-only ge-dev-db-dump account; db_dumps.tf now holds only that identity, its SQL user and the operator's Token Creator grant (no bucket, job or db_dump_image variable). Earlier: Billing export dataset (2026-10-04): billing_export.tf keeps the dataset (US, deletion_policy PREVENT plus prevent_destroy) with an authoritative access list (projectOwners and the Cloud Billing export SA, both OWNER as Google grants it); bigquery API row in required_apis."
    method: "Searched the note for router, main.py and include_router (task deletion router, 2026-10-12): no passage names the API's routers; not otherwise re-read. Earlier: Searched the note for router and main.py; not otherwise re-read. Earlier: Searched the body for callback, github/start, pull-request/start, redirect_uri and authorize: the matches are Cloud SQL IAM wording, and no passage describes these routes. Earlier: Searched the body for main.py, router and include_router: no passage names the API's routers. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the three changed passages against gh api repos/davidbzyk/general-environments/environments (database-migration-dev: custom branch policy, no required reviewers), .github/workflows/migrate-database.yml (actor id, main ref, dispatch or workflow_run, the environment), services/api/src/ge_api/db/cloud_sql.py and mise.toml's control-plane:db:proxy task. The rest of the body was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tmp, mktemp, verify and socket: no passage describes those paths. Earlier: No host state (2026-10-05): read against infra/main-vm/compose.yaml and infra/control-plane/dev/main_vm.tf (the disk is still declared and attached). Earlier: EC2 lane retired (2026-10-05): read against infra/control-plane/dev/main_vm.tf, which no longer declares main_vm_mints_registry_pulls. Earlier: Read against infra/control-plane/dev/db_dumps.tf, variables.tf (db_dump_image removed, alert_email kept for the main VM channel) and tests/db_dumps.tftest.hcl; terraform test 12 passed; live plan 1 add, 2 destroy. Earlier: Read against billing_export.tf, main.tf required_apis and Google's export setup page (the export SA is added as a dataset owner); tests/billing_export.tftest.hcl red then green for dataset, deletion_policy and access list; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green for the dataset, deletion_policy and access list; live project IAM shows the compute SA with roles/editor; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green (dataset, then deletion_policy); terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: Renewal (2026-10-04): read every section against infra/control-plane/modules/cloud-sql (main.tf, variables.tf), dev/main.tf, dev.auto.tfvars, versions.tf, github_migrations.tf, main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server, .github/workflows/migrate-database.yml, services/api settings.py and db/session.py, and mise.toml. Confirmed PostgreSQL 18, db-custom-2-8192, 20 GiB SSD with autoresize, ZONAL, 7-day PITR, connector enforcement, IAM authentication, pool 10 plus overflow 5, the OIDC condition's eight clauses, cancel-in-progress false, e2-small Temporal VM, and the main VM's machine type, image, subnet, egress address, 50 GiB scratch disk, roles, deployer bucket and 300-connection alert. A review found that first pass had skipped three named sources; they were then read: the Migration boundary section against infra/control-plane/scripts/migrate_ge_database.sh, database_target.sh and verify_database_copy.sh (other-session refusal, read-only fence with CONNECTION LIMIT 0, rollback snapshot before the source dump, one-transaction restore, alembic upgrade head, verifier, runtime grants only after it, ownership preflight), the nightly-dump clause against dev/db_dumps.tf (own bucket, no lifecycle rule, force_destroy false, create-only writer), and the linked cutover runbook in full. The dated history paragraphs (2026-09-05 and 2026-09-20) were not re-run. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green; terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: OKF sweep (2026-10-02): read the main VM alert sentence against infra/control-plane/dev/variables.tf and main.tf (alert_email, notification channel), and the local PostgreSQL passage against the same note's retired-database paragraph. Earlier: Stale-claim repair (2026-10-02): read the connector paragraph and the 2026-09-05 transfer note against db/cloud_sql.py (no ip_type, default public IP), db/session.py and infra/main-vm/compose.yaml. Earlier: AWS Batch retired (2026-10-02): read the Main VM paragraph against main_vm.tf and tests/main_vm.tftest.hcl (reads set: env-control-plane, env-web, tunnel, temporal-ca, temporal-main-api, temporal-main-worker); terraform test 16 passed. Earlier (same day, U6): the pin sentence re-read. Earlier: Main VM static egress (2026-10-02, U8): read against main_vm.tf (google_compute_address.main_vm_egress, access_config nat_ip on the VM), network_app.tf (router and NAT removed; iap-ssh the only ingress rule), outputs.tf main_vm_egress_ip; control-plane terraform test 16 passed; a read-only plan against live state shows 1 add, 1 in-place update (access_config only), 2 destroys (router, NAT). Earlier: Terraform 1.16.4 pin (2026-10-01): one sentence on the core pin, read against the required_version lines, mise.toml, mise.lock and the Makefile. Earlier: In-process Cloud SQL (2026-09-30): the rollout paragraph no longer lists laptop proxy supervision as open, since local services connect through the Cloud SQL Python Connector (cutover runbook section 5); re-read against db/session.py and db/cloud_sql.py. Earlier: Parity switches (2026-09-30): the Main VM paragraph now names the AWS worker key secret and the registry puller grant; read against main_vm.tf; main_vm tftest 7 runs pass (not applied). Earlier: Cutover (2026-09-29): dev.auto.tfvars enables the main VM (applied: 33 resources, then the quota grant); read against main_vm.tf and the live plan (no changes from the branch); main_vm tftest 9 passed. Earlier: Deploy every merge (2026-09-29): the migration paragraph now says the workflow runs after each main merge's Build images run (or an owner dispatch making the same decision) and names the workflow_run event, replacing the CI-completion wording stale since PR 527; re-read against migrate-database.yml and github_migrations.tf, which needed no change. Earlier: PR 525 Codex round (2026-09-28): monitoring and Cloud KMS joined required_apis (moved blocks keep the enabled APIs; the live plan shows two moves and no changes), the alert gains an optional email channel, and the operator gets objectUser on the release bucket and the deployer role on the instance; terraform test 7 runs pass. Earlier: PR 525 review, release pointer (2026-09-28): the deployer's custom role is now compute.instances.getGuestAttributes alone plus objectUser on the new release bucket, read against deployer.tf, main_vm.tf and tests/main_vm.tftest.hcl (4 runs pass); terraform plan against live state shows no changes with the VM off. Earlier: Main VM layer 2 (2026-09-28): the Hosted dev VM section is replaced by Main VM, read against main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server (allowed_client_cidrs) and tests/main_vm.tftest.hcl; terraform test (5 runs) passes; the network, peering and vault resources are applied, the VM is not. Earlier: Invite friends (2026-09-25): read against hosted_vm.tf, variables.tf, outputs.tf and tests/hosted_vm.tftest.hcl; terraform validate and test (3 runs) pass; nothing applied. Earlier: 2026-09-20 (PR 444): recorded that the local source's CONNECTION LIMIT 0 fence had lapsed (read datconnlimit -1 on the dev host), what was verified and done about it, and that the application no longer has a default database; the fence and the rename were checked with psql on the dev host, not inferred. Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Existing-storage compatibility: 213 focused API tests passed, including default-store imports, legacy namespace-free replay, original retention and unchanged display filtering. No cloud deployment, infrastructure apply or database migration performed. Prior attestation: provider-schema validation, mocked plan assertions, guard tests, and disposable PostgreSQL 18 transfer/rollback Earlier: Terraform through mise (2026-10-02): re-read the Decision section's pin sentence against mise.toml and mise.lock (1.16.4, both platform URLs name 1.16.4); no text change needed."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T02:10:00Z"
    details: "Plugin-run job (2026-10-11): a paragraph on plugin_run.tf (job, its account and grants, the worker's and deployer's rights, the ignored template); the deployer sentence no longer says it holds no other permission. Earlier: Run again (2026-10-11): attestation only. main.py mounts one more router (run_group_reruns); this note's claims about the API process do not name routers. Earlier: Attestation only (GitHub callback per origin, 2026-10-11): deps.py adds GithubCallback, the query type both GitHub sign-in starts take; this note describes no API dependency or route. Earlier: Attestation only (prompt workspaces, 2026-10-11): main.py registers one more router, prompt_workspaces; this note describes no router list. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): the migration environment is described as a branch policy with no required reviewers, the owner actor and workflow limits being the boundary; the rollout paragraph says the hosted app runs on the main VM; the identity paragraph says local applications connect in-process, the proxy tasks are the operator's, and links CONTRIBUTING.md. PR 604's backup and connector rewordings were not taken: main's later text stands. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; the copy check's scratch folder and the two shell tests' scratch root moved out of the OS temp folder, and no claim in this note names them. Earlier: No host state (2026-10-05): the VM paragraph says no container binds the scratch disk and names the tmpfs scratch folder. Earlier: EC2 lane retired (2026-10-05): the main VM paragraph says the token-creator grant on ge-registry-puller left with the lane. Earlier: Local backups (2026-10-04): the backups paragraph says nightly dumps are kept on the operator's Mac as the read-only ge-dev-db-dump account; db_dumps.tf now holds only that identity, its SQL user and the operator's Token Creator grant (no bucket, job or db_dump_image variable). Earlier: Billing export dataset (2026-10-04): billing_export.tf keeps the dataset (US, deletion_policy PREVENT plus prevent_destroy) with an authoritative access list (projectOwners and the Cloud Billing export SA, both OWNER as Google grants it); bigquery API row in required_apis."
    method: "Read the paragraph and the deployer sentence against plugin_run.tf, outputs.tf, infra/gcpbatch/main.tf, deploy.yml and tests/plugin_run.tftest.hcl; terraform test passed in both roots (15 and 4). Earlier: Searched the note for router and main.py; not otherwise re-read. Earlier: Searched the body for callback, github/start, pull-request/start, redirect_uri and authorize: the matches are Cloud SQL IAM wording, and no passage describes these routes. Earlier: Searched the body for main.py, router and include_router: no passage names the API's routers. Earlier: Developer onboarding recovered from PR 604 (2026-10-06): read the three changed passages against gh api repos/davidbzyk/general-environments/environments (database-migration-dev: custom branch policy, no required reviewers), .github/workflows/migrate-database.yml (actor id, main ref, dispatch or workflow_run, the environment), services/api/src/ge_api/db/cloud_sql.py and mise.toml's control-plane:db:proxy task. The rest of the body was not re-read. Earlier: No OS temp folder in tooling (2026-10-05): searched the body for tmp, mktemp, verify and socket: no passage describes those paths. Earlier: No host state (2026-10-05): read against infra/main-vm/compose.yaml and infra/control-plane/dev/main_vm.tf (the disk is still declared and attached). Earlier: EC2 lane retired (2026-10-05): read against infra/control-plane/dev/main_vm.tf, which no longer declares main_vm_mints_registry_pulls. Earlier: Read against infra/control-plane/dev/db_dumps.tf, variables.tf (db_dump_image removed, alert_email kept for the main VM channel) and tests/db_dumps.tftest.hcl; terraform test 12 passed; live plan 1 add, 2 destroy. Earlier: Read against billing_export.tf, main.tf required_apis and Google's export setup page (the export SA is added as a dataset owner); tests/billing_export.tftest.hcl red then green for dataset, deletion_policy and access list; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green for the dataset, deletion_policy and access list; live project IAM shows the compute SA with roles/editor; terraform plan: 2 to add, 0 to change, 0 to destroy. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green (dataset, then deletion_policy); terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: Renewal (2026-10-04): read every section against infra/control-plane/modules/cloud-sql (main.tf, variables.tf), dev/main.tf, dev.auto.tfvars, versions.tf, github_migrations.tf, main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server, .github/workflows/migrate-database.yml, services/api settings.py and db/session.py, and mise.toml. Confirmed PostgreSQL 18, db-custom-2-8192, 20 GiB SSD with autoresize, ZONAL, 7-day PITR, connector enforcement, IAM authentication, pool 10 plus overflow 5, the OIDC condition's eight clauses, cancel-in-progress false, e2-small Temporal VM, and the main VM's machine type, image, subnet, egress address, 50 GiB scratch disk, roles, deployer bucket and 300-connection alert. A review found that first pass had skipped three named sources; they were then read: the Migration boundary section against infra/control-plane/scripts/migrate_ge_database.sh, database_target.sh and verify_database_copy.sh (other-session refusal, read-only fence with CONNECTION LIMIT 0, rollback snapshot before the source dump, one-transaction restore, alembic upgrade head, verifier, runtime grants only after it, ownership preflight), the nightly-dump clause against dev/db_dumps.tf (own bucket, no lifecycle rule, force_destroy false, create-only writer), and the linked cutover runbook in full. The dated history paragraphs (2026-09-05 and 2026-09-20) were not re-run. Earlier: Read against infra/control-plane/dev/billing_export.tf and main.tf required_apis; tests/billing_export.tftest.hcl red then green; terraform plan on live state: 2 to add, 0 to change, 0 to destroy. Earlier: OKF sweep (2026-10-02): read the main VM alert sentence against infra/control-plane/dev/variables.tf and main.tf (alert_email, notification channel), and the local PostgreSQL passage against the same note's retired-database paragraph. Earlier: Stale-claim repair (2026-10-02): read the connector paragraph and the 2026-09-05 transfer note against db/cloud_sql.py (no ip_type, default public IP), db/session.py and infra/main-vm/compose.yaml. Earlier: AWS Batch retired (2026-10-02): read the Main VM paragraph against main_vm.tf and tests/main_vm.tftest.hcl (reads set: env-control-plane, env-web, tunnel, temporal-ca, temporal-main-api, temporal-main-worker); terraform test 16 passed. Earlier (same day, U6): the pin sentence re-read. Earlier: Main VM static egress (2026-10-02, U8): read against main_vm.tf (google_compute_address.main_vm_egress, access_config nat_ip on the VM), network_app.tf (router and NAT removed; iap-ssh the only ingress rule), outputs.tf main_vm_egress_ip; control-plane terraform test 16 passed; a read-only plan against live state shows 1 add, 1 in-place update (access_config only), 2 destroys (router, NAT). Earlier: Terraform 1.16.4 pin (2026-10-01): one sentence on the core pin, read against the required_version lines, mise.toml, mise.lock and the Makefile. Earlier: In-process Cloud SQL (2026-09-30): the rollout paragraph no longer lists laptop proxy supervision as open, since local services connect through the Cloud SQL Python Connector (cutover runbook section 5); re-read against db/session.py and db/cloud_sql.py. Earlier: Parity switches (2026-09-30): the Main VM paragraph now names the AWS worker key secret and the registry puller grant; read against main_vm.tf; main_vm tftest 7 runs pass (not applied). Earlier: Cutover (2026-09-29): dev.auto.tfvars enables the main VM (applied: 33 resources, then the quota grant); read against main_vm.tf and the live plan (no changes from the branch); main_vm tftest 9 passed. Earlier: Deploy every merge (2026-09-29): the migration paragraph now says the workflow runs after each main merge's Build images run (or an owner dispatch making the same decision) and names the workflow_run event, replacing the CI-completion wording stale since PR 527; re-read against migrate-database.yml and github_migrations.tf, which needed no change. Earlier: PR 525 Codex round (2026-09-28): monitoring and Cloud KMS joined required_apis (moved blocks keep the enabled APIs; the live plan shows two moves and no changes), the alert gains an optional email channel, and the operator gets objectUser on the release bucket and the deployer role on the instance; terraform test 7 runs pass. Earlier: PR 525 review, release pointer (2026-09-28): the deployer's custom role is now compute.instances.getGuestAttributes alone plus objectUser on the new release bucket, read against deployer.tf, main_vm.tf and tests/main_vm.tftest.hcl (4 runs pass); terraform plan against live state shows no changes with the VM off. Earlier: Main VM layer 2 (2026-09-28): the Hosted dev VM section is replaced by Main VM, read against main_vm.tf, network_app.tf, deployer.tf, vault.tf, modules/temporal-server (allowed_client_cidrs) and tests/main_vm.tftest.hcl; terraform test (5 runs) passes; the network, peering and vault resources are applied, the VM is not. Earlier: Invite friends (2026-09-25): read against hosted_vm.tf, variables.tf, outputs.tf and tests/hosted_vm.tftest.hcl; terraform validate and test (3 runs) pass; nothing applied. Earlier: 2026-09-20 (PR 444): recorded that the local source's CONNECTION LIMIT 0 fence had lapsed (read datconnlimit -1 on the dev host), what was verified and done about it, and that the application no longer has a default database; the fence and the rename were checked with psql on the dev host, not inferred. Earlier: PR 426 r2 (2026-09-17T16:06:06Z): the pending job finds the last applied migration from the environment's deployment records, so no-op runs cost no API requests; PR 426 (2026-09-17T15:12:20Z): the migrate workflow also runs on CI completion for main when the tested commit added a migration, gated by a pending job; the trust policy accepts workflow_dispatch or workflow_run; dispatch remains for reruns; then as before: Existing-storage compatibility: 213 focused API tests passed, including default-store imports, legacy namespace-free replay, original retention and unchanged display filtering. No cloud deployment, infrastructure apply or database migration performed. Prior attestation: provider-schema validation, mocked plan assertions, guard tests, and disposable PostgreSQL 18 transfer/rollback Earlier: Terraform through mise (2026-10-02): re-read the Decision section's pin sentence against mise.toml and mise.lock (1.16.4, both platform URLs name 1.16.4); no text change needed."
    status: pass
stale_after: "2027-01-01T00:00:00Z"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/cloud-sql-database-cutover.md"
  - "okf/runbooks/approved-database-migrations.md"
  - "okf/runbooks/nightly-database-dumps.md"
depends_on:
  - "okf/architectures/content-addressed-storage.md"
implements: []
supersedes: []
---

# Architecture: GCP Control Plane

## Decision

GE development uses a dedicated Cloud SQL PostgreSQL 18 instance named
`ge-dev-pg`. LiteLLM keeps a different instance. Terraform core is pinned at exactly 1.16.4 (`required_version`), installed from `mise.lock`; `make` and `mise run` use that binary, never PATH's. Future production gets a
third, new regional instance; no database is renamed or promoted across these
trust and lifecycle boundaries.
An Alembic migration installs `pg_stat_statements` in `query_stats` only when it is absent and `pg_stat_statements.max` is registered in `pg_settings` with `context = 'postmaster'`; an existing installation stays in its schema, and the migration grants no read access.

The database carries compact control-plane state. Task archives, run outputs,
and other large immutable artifacts remain in CAS/GCS. The measured local GE
database was 181 MiB on 2026-09-04 while `.ge-data` was 147 GiB, so moving blob
payloads into PostgreSQL would violate the existing storage boundary.

## Development sizing

The tier is `db-custom-2-13312`: two vCPUs and 13 GiB memory, raised from
`db-custom-2-8192` (8 GiB) on 2026-10-28 after Cloud SQL killed Postgres for
running out of memory. Storage starts at 20 GiB SSD with automatic growth. The
starting disk is already more than one hundred times the measured database size,
so storage autoresize, not speculative allocation, drives growth.

Memory, not `max_connections` (400 by default at both tiers), limits sessions.
A backend holds about 10 MiB once it has touched every table (cached table and
index definitions plus prepared plans) and about 15 to 25 MB under production
queries; at 8 GiB, memory ran out near 200 backends. If `shared_buffers` stays a
third of memory, 13 GiB leaves about 7.6 GiB for backends instead of 4.4 GiB.
One API process can open its 10-connection pool, five overflow connections, and
one dedicated `LISTEN` connection. A worker keeps the 10-connection pool but may
overflow to two connections per running VM (`database_settings` in
`ge_worker/main.py`), so up to 210 at the default `max_concurrent_vms` of 100,
shrinking back when idle; Temporal holds about 44 sessions. At roughly 20 MB a
backend, a full worker overflow alone would need about 4 GiB. Before adding
replicas, measure live connection high-water marks and keep headroom for Alembic
and operator sessions.
`cloud_sql_memory` in `main_vm.tf` alerts when memory stays above 90% for 10
minutes ([memory](../runbooks/main-vm.md#memory)); that alert, not a session
count, is the signal to grow the instance. Managed transaction pooling is not
placed in front of the dedicated `LISTEN` session.

The instance sets `idle_in_transaction_session_timeout` to 10 minutes (a flag that
needs no restart), which ends a session left idle inside a transaction; it does not
reach a backend still running a statement or waiting on a lock, which the API's pool
terminates when it drops that connection. It also sets `log_lock_waits = on` (STA-399,
no restart): Postgres logs a waiter and the holding pid after `deadlock_timeout` (1 s).
`cloud_sql_lock_waits` in `main_vm.tf` alerts when 10 or more client sessions wait on
locks for 10 minutes ([lock pile-ups](../runbooks/main-vm.md#lock-pile-ups)).

Every connection from `get_engine`'s pool (the API, the workers, the dataset orchestrator
and `ge-ingest`) turns PostgreSQL's JIT off for its session, in the one statement
`_note_backend` (`ge_api/db/session.py`) sends as it opens: on a local copy, compiling a
large read took longer than running it. The copies that setting was tried on (2026-12-24) showed no
gain for a custom benchmark's Model groups page, because every run there passed the simple
visibility rule and the shared-run check, the statement that compiled for 4 to 5 s a read, was never
sent ([its timings](analyze-board.md)). Not covered, and still on the server's own
setting: `connect_one` (the control lease and `LISTEN`), the migration engine and Zero.

Development is zonal with daily backups and seven-day PITR (plus the
[nightly dumps](../runbooks/nightly-database-dumps.md), kept on the operator's Mac as the read-only
`ge-dev-db-dump` account, which outlive the instance and the project); the reviewed plan
was applied on 2026-09-05 with no drift in the follow-up plan. The first Cloud SQL restore drill ran on
2026-12-03. A point-in-time clone restored the instance to a chosen minute in 16 min 24 s. The copy was at
main's Alembic head, and none of its 96 tables with `created_at` held a row newer than that minute
([clone drill](../runbooks/cloud-sql-clone-drill.md)).
Before reopening a restored app database, preserve and reconcile the current
session revocation set and drain the WorkOS feed from the restored cursor
([STA-359 procedure](../runbooks/cloud-sql-clone-drill.md#reconcile-session-revocations-before-a-recovered-app-accepts-traffic-sta-359)).
The December 3 drill did not exercise this step.
Production is a new regional instance with its own recovery
objectives, identity, state root, and migration rehearsal.

The separate [Cloud SQL export proposal](../runbooks/nightly-database-dumps.md#independent-cloud-sql-exports-sta-359)
exports the app and gateway databases to an independently owned project.
It has no provisioned resources yet and no Deploy apply path; Dave supplies
the project, bucket, state backend and scoped IAM.

## Access boundary

Cloud SQL rejects direct database connections. Every client uses a Cloud SQL
connector, which encrypts transport and authorizes connection through IAM.
Automatic IAM database authentication removes long-lived database passwords.
The declared operator receives Token Creator only on the two database service
accounts (migrator, runtime) and the read-only dump account (`ge-dev-db-dump`, SELECT
only), which the operator's Mac uses for the nightly local dump. Terraform outputs are
resolved before impersonation, so no database identity can read the remote state backend. Local applications use
the in-process connector; the operator's proxy tasks expose
only a mode-700 per-user Unix socket, not a host-wide loopback TCP listener. New contributors follow
[Contributing](../../CONTRIBUTING.md) for WorkOS and approved access to the shared database, GCS and KMS vault.
Each entry of `developers` (`TF_VAR_developers`, from the owner's root `.env` and Deploy's secret) gets its own `ge-dev-<name>` account from `developers.tf`, which only that
contributor's Google login may impersonate. The account holds Cloud SQL IAM login and the runtime's CAS and vault access, and
`grant_developer.sql`, run as the migrator with that account as `developer_user`, gives its database user application DML.

The migration service account owns schema changes and receives
`cloudsqlsuperuser` on only the dedicated development instance. The runtime
service account receives DML grants directly and cannot run Alembic. The
cutover preflight requires the migrator to inherit database and `public` schema
ownership before it can fence connections or replace the schema. Terraform
state contains neither a database password nor a secret version.

Public IPv4 remains enabled only as transport for connectors off the app network
(developer machines, beast, the Temporal VM, the billing job); there are no authorized
networks and connector enforcement rejects direct connections. The main VM's API and worker
use the same in-process connector (`services/api/src/ge_api/db/cloud_sql.py`), since its
compose file sets `GE_API_CLOUD_SQL_INSTANCE`, and dial the private address
(`GE_API_CLOUD_SQL_IP_TYPE=private`), as Zero does.

Since 2026-11-17 the connector's token calls run in a thread, not on the event loop. With
lazy refresh, the connector refreshes inside whichever open comes within 240 s of the login
token's expiry (`_refresh_buffer`). Its own token calls block (`client.py`, `refresh_utils.py`
in cloud-sql-python-connector 1.22.0), and on 2026-11-17 they stalled every request on the
process for up to 8.5 s. Before each open, `CloudSqlCreator` now checks whether either token
is missing or within that same 240 s. If so, it fetches the Admin API token and the IAM login
token in a thread, one fetch for a burst of opens. The connector gets `_FetchedCredentials`,
whose `refresh` only copies those tokens and refuses an expired one. A token with minutes
left is still used, as the connector alone would use it. A failed fetch fails the open with
Google's own error. Each open logs `cloud_sql_connect connect_ms=… token_fetch_ms=… outcome=…`
at INFO. `token_fetch_ms` is the time it waited for tokens, 0 when none was due, and a failed
or cancelled open logs its wait too. The connector still makes its RSA key pair on the loop, once per connector.

## Migration boundary

The first cutover is deliberately offline because the current database is
small. API, worker, and orchestrator stop; the cutover refuses other source
sessions and holds a database-wide read-only fence; `pg_dump` captures a
consistent source; `pg_restore` replaces the target in one transaction; Alembic
advances exactly once; and table counts, content fingerprints, sequence
positions, constraints, and index validity are verified. Runtime access remains
fenced until copy verification completes, and only then are its grants applied.

Cutover and rollback start a transaction before replacing the public schema.
`pg_restore --single-transaction` keeps large objects and later index creation
in that transaction and emits the final commit.

The pre-cutover target snapshot is the rollback artifact. A failed transactional
restore leaves the old target intact; a later verification failure can restore
the snapshot before any writers are admitted. Verification compares table
counts and content fingerprints, sequence positions, Alembic revision,
constraints, and indexes. After a target write, both databases remain frozen
until that write is reconciled.
LiteLLM's Prisma migrations are never run against GE, and GE Alembic is never
run against LiteLLM.

After the initial cutover, the migration workflow runs on the hourly tick or after a
published release's `Release` run (ADR-0028), not on a merge, migrating when its `pending`
job finds something to apply (the
[migrations runbook](../runbooks/approved-database-migrations.md#release-sequence) lists
the triggers), or on an owner-only dispatch that makes the same decision. The protected
environment has a branch policy and no required reviewer (GitHub API, 2026-12-24); the owner actor and
workflow restrictions provide the authorization boundary. GitHub OIDC is restricted to the
repository, migration workflow on `main`, the dispatch, `workflow_run` or `schedule`
event, and migration environment, and to the immutable owner actor for every event, a
tick's actor being the account that last changed its cron line; it may
impersonate only the migrator service account. The workflow rechecks CI, refuses a commit `main` has passed with a newer migration, serializes migration
jobs, never cancels an in-progress migration, and verifies the exact repository
head with zero pending migrations before reporting success.

## Later control-plane slices

The 2026-09-05 offline transfer verified 105 public tables and revision
`164a1b2c3d4e`. Main's local API on `8001` then connected through the runtime IAM
proxy (since 2026-09-30 it connects in-process, as below); readiness and real
dataset reads passed. The retained local source has
`CONNECTION LIMIT 0` to block ordinary old writers. This is a cutover fence,
not evidence of exhausted Cloud SQL capacity, and does not block superusers.

That fence did not hold. By 2026-09-20 the local source's limit was back at `-1`,
and because `ApiSettings.database_url` still defaulted to it, a process with no
`.env` ran against it unnoticed; its Alembic revision had reached `425a1b2c3d4e`
(2026-09-18). On 2026-09-20 every row in it was verified present in Cloud SQL by
primary key (45 non-empty tables, 0 missing), it was renamed
`ge_retired_20260904` with `CONNECTION LIMIT 0` restored, and the default was
removed so the application refuses without `GE_API_DATABASE_URL` (PR 444). The
local PostgreSQL instance holds, besides the retained `ge_retired_20260904`, only `ge_test*`
databases: test databases and each developer's isolated `ge_test_dev_<user>` (`mise run dev:db`).

The hosted application now runs on the main VM. Since 2026-09-30 laptop services
connect in-process, with no proxy to supervise. Each checkout still needs its own
connection configuration; follow the linked cutover runbook for restart
requirements and rollback artifacts.

Database hosting is the foundation, not the whole Ticket 173 workload. Gateway,
worker, API, orchestrator, web identity, and laptop decommissioning land
separately and consume the database outputs without changing its ownership
boundary. The Temporal server has landed (`modules/temporal-server`): an e2-standard-2
VM in its own VPC, reached through IAP, with its `temporal` and
`temporal_visibility` databases on `ge-dev-pg` under an IAM user that cannot
connect to `ge` ([runbook](../runbooks/temporal-server.md)).


## Shared CAS bucket (2026-12-05)

`cas_bucket.tf` imports the pre-existing `${var.project_id}-cas` bucket under Terraform
management with `prevent_destroy = true`, preserving its live settings (`US-EAST1`,
`STANDARD`, uniform bucket-level access, enforced public access prevention, versioning
enabled, 7-day soft delete, no lifecycle rules, and labels `data_class=cas`,
`environment=poc`, `system=general-environments`). It adds a single CORS rule allowing
`PUT` from `https://${var.public_web_host}` only (derived from `var.public_web_host`, no
wildcard), response headers `Content-Type` and `x-goog-content-length-range`, and
`max_age_seconds = 3600`, so browser trace uploads can `PUT` directly to signed GCS URLs.

## Live workflow traces

`infra/control-plane/dev/workflow_traces.tf` reserves `<project>-workflow-traces` in the
control plane's region. It enforces uniform bucket access and public access prevention,
sets `force_destroy = false` and defines no lifecycle rule. The API starts writing
live batches there when the GCS storage client from #4293 ships.

Terraform manages the entire bucket IAM policy with `google_storage_bucket_iam_policy`.
The next successful Deploy apply removes manual bucket grants missing from that
policy. Make lasting changes in `workflow_traces.tf`.

The bucket policy grants `geWorkflowTraces` (create, get, list and delete objects) to
the main VM runtime when enabled and to each developer service account. The API,
VM workers and billing job share that runtime identity. The policy grants nothing to
the Batch worker, runner, plugin-run or gateway accounts. A refinement job, whose account
has no grant either, reads one run there with a token the API narrows for it
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 14).

Deploy needs to read and set bucket IAM on later releases. The policy keeps
`roles/storage.legacyBucketOwner` for `projectOwner:<project>` and drops the default
project editor and viewer bindings. That owner role allows listing and deleting
objects without granting reads of their contents. Project-level grants still apply.

## Refinement service (2026-12-22)

`infra/refinement` declares the private refinement service
([ADR-0086](../adrs/adr-0086-refinement-service.md)): one Cloud Run service, `ge-refinement`, one
Cloud Run job, `ge-refinement-updates`, that updates the database's tables in a release, and the
accounts, database, bucket, image repository and job events they use. A private repository builds
and releases the image, so Terraform ignores both templates and the service's traffic and scaling. The
[root's README](../../infra/refinement/README.md) lists who may do what.

Only the API's account, the worker's account, the job-event push account and the jobs' account are
granted calls to the service; the deployer can call it too, through its release role. A project editor can still get round the lists on the service, its images and its
topic, and Google's default compute account is one. So the service
also checks the app's signed claim, that a job event came from the push account, and which job a
job's VM belongs to.

The service can sign [State Pack uploads](../adrs/adr-0136-direct-state-pack-uploads.md)
as `ge-refinement-pack-signer`. The bucket grants that account object creation
under `state-pack-uploads/`, the same prefix covered by its one-day deletion rule.

The service account has bucket-wide object access, reads the secret
`ge-refinement-job-keys` and has a user in the database. Its jobs share a separate
account without those grants. They work on files an agent wrote: with
more, one job could read every other job's data. So that account may read the images, report to Batch,
write logs, call the service and open the way to `ge-dev-pg` alone, where it has no user. A job's
VM asks the service for its own run's access and gets a database login on its owner's rows, a storage
token for its run's folder, which lasts an hour at most, and a key for the app's internal routes.
The service closes the login, and ends its sessions, when it hears that the job ended. If it never hears of
it, the login can sign in for as long as the job could have run, and a session that is open goes on
([README](../../infra/refinement/README.md)).

The database role scripts exclude standalone `owner_setting_evidence`, `owner_request_evidence`,
and `owner_artifact_intents` tables in each owner's schema from job grants. The
[role runbook](../../infra/refinement/README.md#service-only-evidence-tables) defines the writer's
responsibility for revoking default grants and the role scripts' ACL checks.
`check_roles.sql` compares every role, membership and grant with a fixed list before and after the
setup. On Cloud SQL the list names Google's own superuser, `cloudsqladmin`, as the giver of what
`cloudsqlsuperuser` gives, doesn't expect `cloudsqlsuperuser` to be the admin of the roles it creates,
and leaves out the one entry Google adds on `public`.

The database, `refinement`, is on `ge-dev-pg` and shares that instance's 400 connections. On
2026-12-22 the instance held about 125 connections, and at most 200 over the seven days before
(the sum of each database's highest hour). A job on 4 processors held at most 4 at once, one for each
processor (counted on 2026-12-23 on a local server). Nothing caps the service's share, or what one
job's login may open. Count again before 25 jobs run at once.

## Billing export dataset (2026-10-04)

`billing_export.tf` keeps the BigQuery dataset `billing_export` (US multi-region,
`deletion_policy = "PREVENT"` in state plus `prevent_destroy`, tables kept on destroy) that Cloud Billing's detailed usage cost
export writes to, and `bigquery.googleapis.com` is a row in `required_apis`. The
export is switched on per billing account in the console (Billing → Billing export →
BigQuery); until then the dataset is empty. Its access list is authoritative: project
owners and `billing-export-bigquery@system.gserviceaccount.com` (both OWNER, the role Google
grants the export account when it is enabled) plus the runtime account as READER, so
BigQuery's default `projectReaders`/`projectWriters` grants never reach billing records
(the default compute service account holds basic Editor). Costs by service and SKU are then one query over
`billing_export.gcp_billing_export_resource_v1_*`.

## Billing job (2026-10-30)

`billing_job.tf` keeps the `ge-billing` Cloud Run job (one task, no retries, a 6-hour timeout,
1 vCPU and 4 GiB; a statement past 5 minutes is cancelled, `compute-usage-metering.md`) and the
Cloud Scheduler job that starts it daily at 00:30 UTC (changed from every sixth hour on
2026-12-01, STA-66 PR 2). The job's command, `python -m ge_worker.billing_job`, fails with
`this build has no billing pass` on an image built from this repository alone. It runs after the worker's folded `usage_close` step closes terminal attempts at each reconcile interval; `cloudbilling.googleapis.com`
in `main.tf`'s `required_apis` enables the Cloud Billing Catalog API for its daily price sync. The job runs as the runtime account, which
already holds the dataset `READER` grant, `roles/bigquery.jobUser` and the Cloud SQL login, so
it adds no database identity. Terraform sets everything but the image. Each release sets the
image to the control-plane digest (`deploy.yml`), so the deployer holds `roles/run.developer` on
the job and `roles/iam.serviceAccountUser` on the runtime account. `ge-dev-billing-scheduler`
holds only `roles/run.invoker` on the job. `var.billing_export_table` names the export table
(`compute-usage-metering.md`).

## Search v2 build job

With the main VM enabled, `search_v2_build_job.tf` provisions
`ge-search-v2-build` as one Gen2 task with 2 vCPU, 4 GiB, a 600-second
timeout and no retries. Its service account connects to Cloud SQL by
private IP through the app subnet using IAM. On the CAS bucket it can
list, read and create objects. The [ranked writer](catalog-search-index.md#publishing-and-refreshing-search-v2)
writes PostgreSQL rows without using those bucket permissions.
On this job the VM runtime has
`roles/run.invoker` and the custom role `geSearchV2Execution`, which
grants `run.executions.get` and `run.executions.cancel`. The control
worker uses the VM identity to run the template without overrides.
See the [grant and image rollout](../runbooks/main-vm.md#search-v2-build-job).

## Retained CLI evidence storage

Retained CLI originals use the existing configured object storage by default.
An optional `GE_API_PROTECTED_EVIDENCE_STORAGE__*` override can select an existing
store. No additional bucket or database migration is required. Worker storage
permissions do not establish agent access: sandbox mounts, injected credentials,
and task configuration determine what an agent receives.

## Main VM (2026-09-28)

`main_vm.tf` declares `ge-dev-main`, an e2-standard-2 Debian 12 VM running as the runtime account, gated on `main_vm_enabled` (default false; `dev.auto.tfvars` sets it true since the 2026-09-29 cutover, when the VM was applied). `network_app.tf` puts it on the `ge-dev-app` VPC (10.123.0.0/24), which also holds `ge-dev-pg`'s private address (private services access on 10.124.0.0/20, 2026-11-10): the main VM and the Zero VM dial it with `GE_API_CLOUD_SQL_IP_TYPE=private`, so their database traffic stays inside the region and is not billed, while laptops, beast, the billing job and the Temporal server (its own VPC) keep the public address; it egresses from one reserved external address (`google_compute_address.main_vm_egress`, output `main_vm_egress_ip`, 2026-10-02; the Cloud NAT is gone), with Private Google Access, two-way peering to the Temporal server's VPC, whose frontend admits the app subnet on 7233 only, and an ingress rule for SSH from the IAP range alone. The VM has a 50 GiB scratch disk with no snapshot policy that no container binds since 2026-10-05 (the control plane's only writable folder is a capped `tmpfs` at `/run/ge`); durable state is in Cloud SQL, GCS and the KMS vault (`vault.tf`). The runtime account reads the two `ge-main-*-env` secrets, the tunnel token, the Temporal CA certificate, the `main-api` and `main-worker` client pairs and the two runner-trust secrets (`ge-main-runner-publication-public`, `ge-main-runner-admission-private`), never the CA key (the AWS Batch key it read until 2026-10-02 left with that lane). The token-creator grant it held on `ge-registry-puller` left with the EC2 lane on 2026-10-05. It also holds `roles/serviceusage.serviceUsageConsumer` on the project, because the storage adapter bills its calls to the project (`quota_project_id`); the first release failed without it. Instance metadata carries the boot script, the compose file and the release watcher, plus the registry host, the Temporal endpoint and TLS secret prefix, the Cloud SQL instance, the release bucket name, the plugin job's name, region and account, the billing job's name and region, the sandbox bake job's name and region (once sandboxes remote state exports its six required outputs), and the Zero VM's name and zone. Releases go through `deployer.tf`'s private bucket `<project>-main-vm-release`: `ge-dev-deployer` writes `release.json` (objectUser on that bucket), reads the VM's metadata (`compute.instances.get`, for the plugin job's name and region and the VM's report subscription) and, since 2026-12-17, receives the VMs' release reports (subscriber on `ge-dev-main-release-reports` and, while the Zero pilot is on, `ge-dev-zero-release-reports`, both declared in `release_events.tf`, as is the bucket notification that wakes each VM). The deployer's VM role cannot change `startup-script`. The billing job's grants (`run.developer` on `ge-billing`, `iam.serviceAccountUser` on the runtime account, `billing_job.tf`) let it run any image as the runtime account; the runtime account only reads the bucket, and the operator has bucket and instance access for `mise run main-vm:release`, which skips the report wait. The deployer is trusted through its own workload identity pool by the Deploy workflow on `main` in environment `production`. Three Cloud SQL alerts in `main_vm.tf` fire when `ge-dev-pg` memory stays above 90% for 10 minutes, when its CPU stays above 90% for 15 minutes (since 2026-11-14), or when 10 or more client sessions wait on locks for 10 minutes; `zero.tf` adds a WAL alert at 3 GiB while the Zero pilot is on (above the 1504 MB `max_wal_size` checkpoints keep; the 80% disk alert was dropped on 2026-11-03 because storage autoresize has no limit). Since 2026-10-18 `alert_email` is set in `dev.auto.tfvars`, so the channel survives every apply; it is keyed `primary`, so a new address updates it in place. `alerting.tf` adds log-based alerts on the control-plane containers' CRITICAL, ERROR and failed-job lines, an alert on each failed or timed-out `ge-billing` execution (since 2026-11-14), alerts on failed or timed-out `ge-sandbox-base-bake` executions and failed job updates, an alert on ERROR-and-above lines from Cloud Run services and jobs, plus uptime checks on the tunnel's `/health` and `/health/api`, all emailing that channel. The VM's and the vault's APIs (compute, Secret Manager, Monitoring, Cloud KMS) are rows in `main.tf`'s `required_apis`. See [the main VM runbook](../runbooks/main-vm.md).

`plugin_run.tf` (2026-10-11) declares the Cloud Run job `ge-plugin-run` that in-app plugins run in: gen2, one task, no retries, a 6-hour ceiling each run overrides, 2 CPU and 8 GiB, as its own account `ge-dev-plugin-run`. The size is the live job's, set with `gcloud run jobs update --cpu --memory` because Terraform ignores the template; it was 4 CPU and 16 GiB from 2026-11-09 to 2026-11-12, while alert triage's fixer ran in this job, and every plugin and chat that runs here shares it, since Cloud Run sizes a job, not an execution. The job's filesystem is held in that memory, so the files a run stages count against it: analysis `17b804ea` filled 8 GiB on 2026-11-02 before #1426 cut what a run stages, and no hour's 99th-percentile memory has passed 5.6 GiB since 2026-10-14 outside the fixer's two days. That account reads and creates CAS objects, deletes only under `staging/`, and bills storage calls to the project; Terraform gives it no secret except alert triage's four named ones (see "Alert triage's steps"), since the worker grants it each run's `ge-plugin-<id>` secret. `ge-batch-worker` holds `run.jobsExecutorWithOverrides` and `run.viewer` on the job, and `infra/gcpbatch` lets it administer `ge-plugin-` secrets as it does `ge-job-` ones. Terraform ignores the job's template because provider 7.33.0 has no sandbox launcher field; the deployer holds `run.developer` on the job, acts as its account, and reads the `ge` repository (Cloud Run resolves the new image as the caller), so Deploy sets the image with `--sandbox-launcher` on each release.

`sandbox_bake_job.tf` (2026-12-29, STA-1845) declares the Cloud Run job `ge-sandbox-base-bake` in `var.region` (`us-east1`): Gen2, 1 task, parallelism 1, 0 retries, `7200s` timeout, 1 vCPU, 1 GiB, `deletion_protection = false`, command `["python", "/app/scripts/sandbox_bake_job.py"]`, and `lifecycle.ignore_changes` on container `image`, `args`, `client`, `client_version` and `launch_stage`, running as the dedicated `ge-dev-sandbox-baker` service account. The baker account and its release-bucket grants exist whenever `main_vm_enabled` and `sandbox_settings_enabled` are true; the job, its job-scoped deployer role, its two alerts in `alerting.tf` and main VM metadata (`ge-sandbox-bake-job`, `ge-sandbox-bake-region`) are provisioned once `data.terraform_remote_state.sandboxes` exports all six required bake outputs (`sandbox_project_id`, `vms_subnetwork`, `outputs_bucket`, `ssh_ca_key_version`, `environment_name`, `sandbox_bake_events_subscription`). On the release bucket, the baker holds custom exact-object grants only (`geSandboxBakeInputRead` for `storage.objects.get` on `sandbox-base/input`, and `geSandboxBakeState` for `storage.objects.create`, `storage.objects.delete` and `storage.objects.get` on `sandbox-base/state.json`), with no bucket listing and no access to `release.json` or `zero.json`. The deployer holds `roles/iam.serviceAccountUser` on `ge-dev-sandbox-baker` alone and the job-scoped custom role `geDevSandboxBakeDeployer` (`run.executions.get`, `run.jobs.get`, `run.jobs.run`, `run.jobs.update`, with no delete and no project-only `run.operations.get`), alongside its existing release-bucket `roles/storage.objectUser` and `ge` Artifact Registry reader grants.

The API runtime uses ADC for named analysis-file deletion; `main_vm.tf` grants
`storage.objects.delete` only under CAS `plugin-runs/`. The worker uses its
impersonated identity with the separate grant in `infra/gcpbatch`.

## Job events on Pub/Sub (2026-10-30)

Jobs wait for events, not timers (`temporal-orchestration.md`, Waking and timers), and three
topics carry them. The third, `ge-plugin-batch-events` (`infra/control-plane/dev/plugin_batch.tf`,
2026-11-11), receives the `JOB_STATE_CHANGED` notices of plugin runs on the Batch lane (jobs
`ge-plugin-batch-<32 hex>`), kept apart from `ge-batch-events` because that route wakes job rows by
a UUID key and the consumer takes one route per subscription. Its route (`PLUGIN_BATCH_EVENTS`)
wakes the queued analysis whose stored `execution` ends in the notice's `/jobs/<id>`, matching on the
job id alone, since Batch's `JobName` names the project by number and the stored run names it by ID
(until 2026-12-13 it compared whole names and woke no run). It has the same per-deployment
subscriptions and grants as the other two; `plugin_batch.tf` also gives `ge-dev-plugin-run`
`batch.agentReporter`, `logging.logWriter` and `artifactregistry.reader`, so it can be a Batch VM's
account, and lets the worker act as it (`iam.serviceAccountUser`). `ge-batch-events` (`infra/gcpbatch/batch_events.tf`) receives each Batch
job's `JOB_STATE_CHANGED` notification; the Batch service agent holds the publisher grant.
`ge-run-events` (`infra/control-plane/dev/plugin_run.tf`) receives, through the
`ge-run-events` log sink, the Cloud Audit `system_event` entry `/Jobs.RunJob` that ends an
execution of `ge-plugin-run` (plugins and Task QA) or, when the main VM is enabled,
`ge-search-v2-build`. The [Search waiter](../runbooks/worker-loop.md#search-v2-builds)
uses the same subscription.
Each deployment named in `event_deployments` (default `["prod"]`) gets its own subscription on
each topic (`ge-batch-events-<deployment>`, `ge-run-events-<deployment>`; 60 s ack deadline,
seven-day retention, no expiry), so stacks sharing the project never take each other's messages;
the worker account holds the subscriber grant. The log metric `ge/missed_events` counts the
reconcile's `batch event missed` and `cloud run event missed` lines: one per Batch job whose state
no longer matches its handle's, or Cloud Run execution that ended, with no event marked and its
last event (a Batch job's latest status event, or its creation when it has none; an
execution's completion) over
`EVENT_DELIVERY_SECONDS` (120 s) old, logged only where that subscription is configured. A Batch-lane plugin run that
`mark_cloud_run_looks` finds ended with no look logs `batch event missed: plugin run <name> ended
at <time>`, counted only where `ge-plugin-batch-events` is read, so the metric's `source` label is
`batch`; until 2026-12-13 it logged as `cloud run event missed`. Several
missed Batch transitions log as one line. A worker more than that far behind on a wake it was sent logs the same line. The alert
policy "GE missed job events" fires on any such line in a 5-minute window, which also covers a
consumer that stopped.

A topic for sandbox machines, `se-sandbox-events`, is declared in
[`infra/sandboxes/events.tf`](../../infra/sandboxes/events.tf) (STA-1161, 2026-12-22) and exists once a
release applies it. It is in the sandbox project, and the sandbox launcher account reads its
per-deployment subscriptions. The main VM's `api` and `worker` get the `prod` one's name (below);
no code in this repository reads it yet, so the metric and alert above do not cover it.

The same topic feeds `se-sandbox-host-bake-events`, a separate pull subscription
that `ge-dev-sandbox-baker` holds `roles/pubsub.subscriber` on. Terraform passes
its full name to the main VM in `ge-sandbox-bake-events-subscription` and to
`ge-sandbox-base-bake` in `GE_SANDBOX_BAKE_EVENTS_SUBSCRIPTION` once the
sandboxes state exports the output.

A second one, `se-sandbox-build-logs`, is declared in
[`infra/sandboxes/build_events.tf`](../../infra/sandboxes/build_events.tf) (STA-1189) for what a
sandbox image build prints. A log sink passes it the serial port 1 lines of `se-sbx-build-` VMs that
start with `se-build:`, and the launcher account may read its per-deployment subscriptions. The main
VM's `api` and `worker` get the `prod` one's name (below); no code in this repository reads it yet.

Thirteen `infra/sandboxes` settings reach the main VM's `api` and `worker` containers through
`data.terraform_remote_state.sandboxes`, main VM metadata (`ge-sandbox-*`), `/etc/ge/release.conf`,
`/opt/ge/deploy.env` and `infra/main-vm/compose.yaml` (keys with no value, so unset or empty
outputs stay absent). Two of them are the `prod` subscriptions above, to events and to build log
lines. `sandbox_settings_enabled` defaults to `false` in
`infra/control-plane/dev/variables.tf`, keeping remote state unread until switched on
(`okf/runbooks/main-vm.md`, "Sandbox settings from Terraform").

## Plugin trigger subscriptions (2026-11-07)

A plugin that declares `[trigger]` in its manifest is started by messages on a topic this project
already holds, and `infra/control-plane/dev/plugin_trigger.tf` adds what the worker needs to
read it. `var.plugin_triggers` maps a manifest's subscription name to its topic and to the
secrets its intake reads; alert triage's row names Gmail's watch topic `alert-triage-gmail`
and the secrets `alert-triage-gmail-oauth-client`, `alert-triage-gmail-refresh-token`,
`alert-triage-github-app` (the App key the intake mints a read token from to see a recorded pull
request's state), `alert-triage-slack-bot-token` (renewal before expiry posts failures at most once a day) and
`alert-triage-gmail-web-client` (the Sign in again link), all owned by deep-alert-triage's Terraform.
A row's `writes` lists the secrets a sign-in replaces; the worker account gets
`roles/secretmanager.secretVersionAdder` on those (alert triage: the Gmail client and refresh
token), so the API can store a new sign-in but reads nothing more through that grant. Each deployment in
`event_deployments` gets a pull subscription `<name>-<deployment>` (120 s ack deadline, since an
intake reads its source before the ack; seven-day retention, no expiry), so a stack never takes
another's messages, and the same account that pulls the other event subscriptions
(`ge-batch-worker`) holds `roles/pubsub.subscriber` on it and `roles/secretmanager.secretAccessor`
on the named secrets. Nothing is pushed to the app: the existing push subscription on the topic
keeps serving the standalone listener until alert triage's cutover. The worker consumes these
only where `GE_WORKER_PLUGIN_TRIGGER_PROJECT` is set (`okf/runbooks/worker-loop.md`, "Trigger-started
runs"). `tests/plugin_trigger.tftest.hcl` pins the names, the pull-only subscription and the grants, each to `ge-batch-worker`.
Applied by the release that carries it (ADR-0028), never from a lane.

### Alert triage's steps (2026-11-08)

Alert triage's trusted `before` and `after` steps run in the plugin job as `ge-dev-plugin-run` and read what the standalone bot read, so `infra/control-plane/dev/alert_triage.tf` gives that account `roles/secretmanager.secretAccessor` on five named secrets (`var.alert_triage_secrets`): `alert-triage-github-app`, `alert-triage-github-oauth-token`, `alert-triage-gmail-oauth-client`, `alert-triage-gmail-refresh-token` and `alert-triage-slack-bot-token`. This is the only secret role Terraform gives the account, and `packages/ge-core/tests/test_plugin_run_access.py` fails on any other. The secrets are owned outside this root, so a grant on one that does not exist fails at apply. The file also creates `alert-triage-reader`, which holds `roles/monitoring.viewer`, `roles/logging.viewer`, `roles/errorreporting.viewer` and `roles/browser` (2026-11-10: it holds `resourcemanager.projects.getIamPolicy`, the project policy read `iam_policy` makes, and changes nothing), and gives only `ge-dev-plugin-run` `roles/iam.serviceAccountTokenCreator` on it: the triage role carries a one-hour token of that account, not the job's own. Since 2026-11-14 the file also creates `alert-triage-resolver` with the custom role `geAlertTriageErrorResolver` (`errorreporting.groupMetadata.get` and `.update`, `errorreporting.applications.list` and `errorreporting.groups.list`, the four Google's IAM table names for `groups.get` and `groups.update`: read and update an Error Reporting group, which is its status, `MUTED` included, and its tracking issue links), which only `ge-dev-deployer` may mint (for the post-release resolver step); the shared plugin-run account cannot. The API, `clouderrorreporting.googleapis.com`, is a row in `local.required_apis`. The stock `roles/errorreporting.user` was not used: it also deletes error events and edits notification rules. The Deploy workflow takes the target repository's owner as the plugin's PR identity, accepts a group marker only from a pull request that login opened and only that login edited, mints the resolver's token and uses it after a successful release (issue 1881); until the role is applied, that step only warns. `tests/alert_triage.tftest.hcl` pins the five secret names, the reader's four roles, the resolver's four permissions and project, the API row and both mint grants (`okf/architectures/alert-triage.md`). `plugin_trigger.tf` gives `ge-batch-worker` read on the trigger's secrets and, from each trigger's `writes` list, `roles/secretmanager.secretVersionAdder` on the two Gmail secrets a sign-in replaces; `tests/plugin_trigger.tftest.hcl` pins both sets. Applied after the merge, never from a lane.

## Review runner account (2026-11-15)

`review_runners.tf` declares `ge-review-runner`, the account of the Batch VM a review job's GitHub Actions runner runs on ([review runners](review-runners.md)). It holds `batch.agentReporter` and `logging.logWriter` on the project and `artifactregistry.reader` on the `ge` repository, and the Batch worker may act as it (`iam.serviceAccountUser`). It holds no secret, bucket or database role, because that VM runs code a pull request's author wrote; `packages/ge-core/tests/test_review_runner_access.py` fails when any other Terraform file names the account. `terraform output review_runner_service_account` is the value of `GE_API_REVIEW_RUNNERS_SERVICE_ACCOUNT`. The API mounts the route that starts those VMs, `/github/review-runners`, in `main.py`; it answers 404 until its five settings are in the control-plane env.

## Runner readiness at startup

The API configures publication verification before its background capability report.
A stale configured runner tag can therefore adopt an existing signed replacement
without waiting for the first API request to configure trust.

## Measuring API read latency (2026-10-11)

API responses expose `Server-Timing` for time to headers (`api`), driver execution
(`db`), connection acquisition (`db_connect`) and authentication (`auth`),
including unhandled 500 responses.
Timing wraps the full FastAPI middleware stack. Authentication time includes its SQL and
connection acquisition. The production pool measures each acquisition attempt, including
the wait, pre-ping and connection creation when applicable. An attempt that times out
still contributes its elapsed time to `db_connect_ms`.
The web bridge forwards those timings and adds its fetch-to-headers interval as
`upstream`; that interval excludes WorkOS processing before the bridge.
A controlled-clock bridge test checks the exact elapsed upstream interval.

Since 2026-12-24 an answer that fails after its first bytes ends as a broken connection,
so a browser or the CLI reports a cut download instead of keeping part of a file as a whole
one. Middleware that sees answers is written as a plain ASGI wrapper for this reason:
`app.middleware("http")` closes a failed answer as a finished one, and a route behind it
never hears from `request.is_disconnected()` that its reader left.

Each completed request logs an `api_request` record through Uvicorn's configured
error logger at INFO level, with the route template,
method, status, header and total duration, SQL count and those intervals, and,
since 2026-11-05, the caller's internal user id as `user` (`null` when the request
named no known account). Since 2026-11-17 it also carries `loop_cpu_ms`, the event loop
thread's CPU time while the request was open, counting every task on the loop. A value near
`duration_ms` means the loop was computing. A low value while `db_ms` is high means the
request waited. Requests open at the same time share that figure, so it shows a stall but
not its owner. `loop_slow_step` names the task that held the loop.

Since 2026-12-09 the line also carries two stage times, `scrubber_ms` and `bucket_ms`,
and the vault-read count `scrubber_secrets`; since 2026-12-24 `scrubber_shared` counts the keys
a request took from another build's read.

- `scrubber_ms` is the wall time of each run scrubber build, timed in
  `credential_scrubber` and `_missing_source_scrubber`, which every route's build goes
  through. It includes the build's own SQL, which `db_ms` also counts, and its vault
  reads: each secret's blob GET and its KMS decrypt. None of that is in `bucket_ms`.
  A build reads its keys in batches. The keys of a credential list and a run's gateway
  keys are each read together, on the shared storage pool (`run_blocking`). A key missing from the vault is then traced to its replacement
  through the session, one key at a time. Capture contexts are still read one by one.
- Builds that overlap share reads of people's saved keys (STA-1493): a build that needs a
  key another build is reading at that moment waits for that read. Only a running read is
  shared, and it is forgotten when it ends, so no key is kept between requests, and each
  build still takes its list of keys from the database. When a shared read fails, the
  waiting build reads the key itself. A run's gateway keys and capture contexts are never
  shared: a mint writes a gateway key again under the same reference, often in the worker.
- `scrubber_shared` counts those shared keys, once per key and build. They are not in
  `scrubber_secrets`, so in a burst of reads the first falls and the second rises.
- `scrubber_secrets` counts the distinct references a build read. A build reads each
  reference once, so a bound key that is also in its owner's list counts once. A
  regrade's two builds share their reads. A malformed reference or a deleted blob raises
  `SecretNotFound` before the decrypt, so KMS decrypts can be fewer than the count.
- `bucket_ms` covers two steps. The first is `_phase_bucket`, a gcpbatch lane's
  credential and client build. It mints no token. The impersonated credentials mint
  theirs on the client's first request. The second is the manifest GET in
  `load_stored_tree` and `retained_log`, on any lane. When that GET is the first on a lane
  client from `phase_storage`, its time also includes the token mint and the connection.
  GETs after the manifest are not timed. Neither is the live relay's first GET
  (`phase_named_store`), so a live read's mint and connection are not in `bucket_ms`.

Since 2026-12-16 the four completion preview GETs also log `completion_outcome` and four
stage times, only when the handler reached `completion_preview`: `completion_outcome` is
`ready`, `cancelled`, `error`, or `refused_` plus a fixed refusal class (`launch`,
`configuration`, `hold`, `regrade`, `judge`, `round`, `task`, `source`, `credential`,
`revision`, `unavailable`, `deadline` or `http_<status>`), never a message, id, query
value or secret; `completion_stored_page_ms` is the stored page read and acceptance
check, `completion_gap_ms` the fold/live fallback read, `completion_source_job_ms`
`_source_job` and `completion_agent_credential_ms` each `_agent_credential` call. Other
requests omit those five keys.

`GET /trials/{trial_id}/artifacts` also logs request shape flags (`artifacts_outputs`,
`artifacts_task_log`, `artifacts_paged`), five stage times (`reader_ms` around
`_read_resolved_artifact`, `outputs_manifest_ms` around the manifest read in
`_output_catalog`, `outputs_dir_ms` around `_run_folder(outputs_only=True)`,
`outputs_sniff_ms` around `_run_serves`, and `archive_scan_ms` around `_scan_archive`),
and four unmasked counts (`output_files_count`, `output_archives_count`,
`output_archives_bytes`, `output_refused_count`), never trial IDs, paths, or artifact
names. `Server-Timing` is unchanged, and other requests (including preview and download
routes that share `_output_catalog` or `_scan_archive`) omit those twelve keys because
only `list_trial_artifacts` sets `artifacts_outputs`.

Stages run by concurrent tasks of one request add up, so a stage can exceed
`duration_ms`.

Since 2026-11-17 the API times every step of every task it starts (`time_loop_steps` in
`performance.py`). The lifespan installs it before any start-up work and removes it after
its last cleanup, in a `finally` that runs however start-up or shutdown ends. Every task
started during start-up or shutdown is timed. The lifespan's own steps are not, because
Uvicorn created its task before the timer existed.
A step that holds the loop thread for more than `SLOW_STEP_CPU_SECONDS` (0.2 s) of CPU
logs one `loop_slow_step` record through the same logger at WARNING level. The 0.2 s is a
logging threshold and limits nothing. The record has these fields:

- `cpu_ms` and `wall_ms`: the step's CPU and wall time.
- `gc_ms`: the time the loop thread spent in GC passes inside the step, from
  `gc.callbacks`.
- `task`: the task's name.
- `route`: the route template of the request that started the task, `"unmatched"`
  before the request matched one, or `null` for a task no request started.
- `coro`: the task coroutine's qualified name.
- `at`: the coroutine frames the task stopped in, outermost first, each as
  `module.qualname:line`. It is empty when the slow step ended the task.

It carries names and code locations only, never arguments, ids or SQL. It cannot see CPU
spent outside a task step: asyncpg decoding rows, Uvicorn parsing HTTP, and the SSL
transport all run as protocol callbacks. Nor does it log task steps that each stay under
the threshold, however much CPU they add up to. A stall in `loop_cpu_ms` with no
`loop_slow_step` record therefore came from those callbacks (or a GC pass one of them set
off) or from many task steps that were each under 0.2 s. SQL text, parameters and actual
URLs are not included in either record. Rows and the 1 s threshold
(`STATEMENT_LEDGER_DB_MS`; 2026-11-19 status 200 `db_ms` p50 110.08 ms against status 201
`db_ms` p50 8094.92 ms) freeze on the final body, and when close runs in the
middleware finally for an abort. A finished call stays a raw interval until driver
time reaches that threshold, then folds into its shape, so a short request never
projects. When driver time reaches that threshold the line includes `db_statements`
(shape, count, total_ms, longest_ms, the longest call's UTC interval, backend pid
when it is known, and a lock-failure SQLSTATE only). Under the threshold at the
final body the field is omitted, even when later SQL pushes `db_ms` over 1 s. SQL after
the final body, including a response background task, cannot open or join those rows.
Counters still include that later driver time. After the log the request keeps no shape
rows. Shapes are safe projections. This measures and changes no behaviour. Streaming
responses pass through without buffering; header timings exclude later stream
work, while the completion log includes it. Failed driver executions count too.
Admission tests use a controlled clock to separate principal and process slot
waits from the subsequent read time. Required and optional authentication
dependencies are checked through HTTP with a controlled identity-call duration.

Since 2026-12-23 the API builds its own description (`/openapi.json`) on a thread kept for
that, on the first read after each start (`_build_openapi_off_the_loop` in `main.py`).
Built on the loop, it held every other request for 3.6 to 11.8 s of CPU, logged as a
`loop_slow_step` with route `unmatched`. One thread runs one build at a time, so readers
that arrive together share it and take no thread from the pool `asyncio.to_thread` uses.
A build that fails stores nothing. The build still competes with the loop for the GIL, so
other requests slow down while it runs. They no longer wait for its end.

Since 2026-12-09 the same GC callback also keeps each full collection (generation 2) that
any API thread runs, because a pass on another thread holds the GIL against the loop too.
The callback only records the pass: a write from inside it could re-enter the stream whose
allocation set the pass off. The loop's next task step, or the timer's removal, logs one
`gc_full_pass` record per pass through the same logger at INFO level. A pass already under
way when the timer is installed reaches the callback only at its end, so it logs nothing.
The record's fields:

- `wall_ms`: the pass's wall time.
- `user_ms`, `system_ms`, `major_faults`, `minor_faults`, `voluntary_switches`,
  `involuntary_switches` and `blocks_in`: the change in the collecting thread's
  `getrusage(RUSAGE_THREAD)` across the pass, each null where the platform has no
  per-thread usage, as on macOS.
- `collected` and `uncollectable`: what the pass found, from `gc.callbacks`.
- `allocated_blocks`: `sys.getallocatedblocks()` after the pass, standing in for heap size.
  It is used because an exact count of tracked objects took 21% to 23% of a full pass's own
  time on synthetic heaps of 0.7M to 4.0M tracked objects, against about 1% for this count.
- `loop`: whether the loop thread ran the pass.

When wall time is close to user plus system time, the heap's size is the cost. Voluntary
switches or block reads point to blocking, major faults to paging, and involuntary switches
to CPU contention inside the VM. Wall time far above CPU time with few switches suggests
the hypervisor took the CPU. The record measures and changes no behaviour.

To remove the startup object graph from those full collections, `_GracefulServer.startup` in
`services/api/src/ge_api/serve.py` calls `gc.collect()` and `gc.freeze()` after
`uvicorn.Server.startup` finishes lifespan initialization ([ADR-0060](../adrs/adr-0060-api-startup-gc-freeze.md)).
No `gc.unfreeze()` runs on shutdown because the container process exits, and keeping the freeze
in `serve.py` avoids undoing `conftest.py`'s test-collection freeze during `lifespan` tests.
Since 2026-12-24 (STA-1573) `ge_api.serve` also builds the API's routes and Harbor's agent
classes before it takes the port (`_build_early`, ADR-0060), so no first request builds them on
the event loop. A build that fails is logged and left to that request.
Workers (`ge_worker`, `ge_orchestrator`) and `ge_gateway_runtime` are not changed because they
do not run `time_loop_steps` or serve the API's HTTP and SSE loop, and have no measured
worker GC baseline.

Revision `8c12e7d4a690` adds partial indexes for current task pages, ordered by
`created_at DESC, task_id DESC`, with a second index led by `contributor_id` for
My Tasks. Both exclude superseded versions. Builds use PostgreSQL's concurrent
index operations; rerunning an interrupted build replaces an invalid index and
retains a completed one. Downgrades drop the indexes within the migration
transaction so a later refusal rolls back the entire downgrade. Application pool
sizes and process counts are unchanged. No shared response cache is introduced.

## Usage observability (2026-11-05)

Who is on, which pages they open and which routes are busiest come from log lines in the
`_Default` bucket, which has Log Analytics on (`google_logging_project_bucket_config.default`
in `dashboard.tf`, 30-day retention). The upgrade is one-way. Upgrading and querying cost
nothing. No log-based metric is added, because those bill per data point.

- `get_current_user`, `get_optional_user` and the blog draft-token path of `get_draft_author` call
  `performance.record_user`, so every authenticated `api_request` line carries `user`.
  Browser sessions, API keys, draft tokens and dev users are covered alike.
- The shell (`web/src/components/app-shell.tsx`) posts each signed-in pathname to the web
  server's own `POST /api/usage/page-views` (`web/src/app/api/usage/page-views/route.ts`),
  not to the API. It logs one `page_view {"path", "user"}` line from the `web` container
  and calls no API and no database. An API page-view route cost a full identity resolve per
  navigation, about 14 queries (production `/sync/token` lines, 2026-11-05), on top of the
  2 to 7 API calls a page already makes. `user` is the WorkOS user id the web session holds
  (`identities.subject`), in a build that signs people in, or the dev bridge's user
  locally. A path with a query string or fragment is refused (400), and so is a call with
  no session (401).
- Six SQL charts sit in the "GE control plane" dashboard's `dashboard_charts` rows, as a
  `sql` row beside the metric-filter rows:
  - users online (distinct `user` per 5 minutes; an idle Zero tab refreshes `/sync/token`
    every 4 minutes);
  - page views by area (first path segment), hourly;
  - people by area;
  - busiest routes, requests per hour (the top 10 by count, as a breakdown);
  - slowest routes by p95 `headers_ms`;
  - 5xx responses by route.
  The route charts leave out `/health*`, which uptime probes hit every minute.
- Monitoring drops an empty measure `column`, so a count measure sends none. The
  2026-11-05 probe dashboard showed this, and `main_vm.tftest.hcl` holds it.
  Logs written before the upgrade are not in the view.

Rules this sets for users: every API request is logged with the account's internal id and
every signed-in page view with its WorkOS user id (no name or email), for 30 days. Anyone with
log read on the project can query them, and no third party receives them.

## Page read budget (2026-11-16)

Three more log facts say how many REST reads a page view costs and why a read left Zero. They
change no page's behavior, and `web/src/lib/page-reads.json` is their one registry: the two
line tags, the page and view shapes, and every fallback reason.

- `api_request` lines carry `page` and `view`. The web bridge (`api-transport.ts`, all four
  forwards) reads the request's `Referer`, keeps its pathname and `?view=` (or `?section=`),
  and sends `x-ge-page` and `x-ge-view`. `performance.py` logs each when it fits the registry's
  shape and `null` otherwise, so a request with no page (CLI, API key, server side) is `null`,
  never an error. The API holds equal copies of the two shapes, and a test holds them equal. A benchmark
  read made by the browser cache's worker carries the asking page in its cache command, which the worker
  passes as the fetch's `referrer`, so the log names the page and not the worker script.
- `page_load {path, view, nav, content_ms, token_ms, connected_ms, first_rows_ms, user}` is a
  beacon the shell's clock and each page's primary-data component send once per page view
  (`useMarkContent`). A page view is a path plus a view; a sort or offset is not one. `nav` is
  `hard` or `soft`; a hard load counts from the browser's own zero. The sync-token and
  connected times belong to the client, so a soft navigation that finds them already passed
  reports 0, and `null` means the event never came. A mark runs on every render of its page, so a page
  kept mounted across a page view marks the next one; a view kept mounted behind `hidden` (Prompts and
  Task QA on a custom benchmark) sits inside `ViewShown`, so only the view on screen can time a page view.
  A page view that starts hidden, or is hidden before its content mark, sends no `page_load` while keeping
  its `afterContent` work; a later navigation while visible is a fresh page view that reports normally (STA-1584).
  `afterContent` runs work a page holds back until that mark, as the benchmark pages do for the code of
  the tabs they load on use (`datasets/custom-benchmarks.md`).
  A page marks when the view rendered for this viewer is on screen: its main branch's data is present and no
  loading or failure branch is showing. `queryView` (`page-reads.ts`) reads a query as `loading`, `failed` or
  `content`, and a failed read replaces the cached data unless the page keeps it beside its notice (a 401, 403
  or 404 alone replaces it on the Benchmarks library, the custom benchmark's Tasks, the Standard leaderboard and the
  catalog Leaderboard tab).
  The Benchmarks library, Campaigns list, campaign board, runs table, catalog Tasks view and catalog Leaderboard
  tab, the custom benchmark's Tasks, Run scores and Standard leaderboard, Dataset imports, the Settings Plugins list, a restored Task QA
  conversation and the Model groups leaderboard mark by it. A page whose failed read replaced its cached rows, a
  board whose tiles are pending, a runs endpoint that is not deployed, a `building` leaderboard (Standard, Model
  groups and the catalog tab), a catalog leaderboard whose first read failed and a benchmark detail that is pending or refused send nothing; the Plugins list and the custom
  benchmark's Tasks keep their cached rows beside the failure notice, so they mark. The campaign board, Model
  groups, the custom benchmark's Tasks, the runs table and the Standard leaderboard hold the rule by an explicit
  condition, since one query cannot decide their view. The Harbor checks view of Settings Plugins times its saved
  pick, not the plugin list. A model group leaderboard whose setup holds no groups marks once the summary confirms it, not on the
  opening answer. The Community index, the Prompts workspace and the Settings API keys, Activity, People,
  Organizations, Profile, Repositories and Compute usage sections (its month list when no month shows, else the
  selected month's books) mark by `queryView` with `keepsData: true`, so a failed refetch keeps their cached data
  and they still mark; a test holds that for each. The Prompts workspace's test keeps its view mounted hidden, as the
  custom benchmark page does, since a new view's listing refetches on mount and clears a cached error before the first
  mark. A Model groups page whose saved tasks are unavailable marks nothing, even with a page cached or stored. The Analyze view (its rows page, or its run list on the Analysis workspace, once the Model
  groups choice has settled), Settings Credentials, Settings Failed runs and the Task QA workspace's own panels
  hold the rule by an explicit condition, since no one query decides their view; the Failed runs form and a Task QA
  start panel mark at once. Settings Credentials marks once both vault reads settle and its module draws, and a failed self-hosted servers
  or saved usage read draws its notice beside the page without blocking the mark. The Harness library (`/harnesses`) marks by `queryView` with `keepsData: true` on whichever of the public catalog or private versions tab is active, and Harness source (`/harnesses/[name]` and `/harnesses/versions/[versionId]`) marks once catalog/version metadata, the tree (including empty trees and external-only upstream notices), and any selected file preview have settled; a 404 tree (such as `claude-code`'s original source until `STA-470`) is a failed read and emits no `page_load`.
  Since STA-1551 the trial page, the task page, the `/tasks` sections and a workflow run page mark too. The trial
  page's content is its header, the transcript's first steps (or `No transcript yet`) and the verdict (or `Not
  graded`): later transcript chunks, the artifact list and gradings are not waited for. Since STA-1584 the trial
  and workflow run pages wait for their lazy content modules to draw: the transcript viewer when a transcript is
  shown and the verifier panel when a verdict is shown (and the preview grading module on a preview trial) on
  the trial page, and the transcript viewer on the run page. The task page waits for its instruction, criteria
  and shown run-transcript modules to draw, and Settings Credentials waits for its module. The task page marks on its
  workspace read, or, opened on Files or Runs (`?view=`, `?file=` or a linked analysis), on that section's own read.
  Benchmarks, Tasks and its sub-tabs, Evals and Workflows mark on their list's read; all but Drafts and Forks keep
  cached rows beside a failed refetch, so they mark, and a sub-tab whose rows are not in yet shows the default tab,
  which is what the mark times. EDD marks once its board list and the board it shows are read, or on an empty
  list; each keeps its cached data beside a failed refetch. Eval planner marks when the draft list is visible,
  even if empty. App Library also waits for the catalog summary and the current search results, including
  an empty result. Cached answers still shown after a failed refresh count. Results from the previous
  filter shown while a new search loads do not. Plan waits for the selected draft when there is one.
  Convert, Seeds and Previews use the same draft condition, without waiting for a preview response.
  Traces waits for the workflow list; it does not wait for the recorded sessions.
  A run page marks once the selected session's first steps are on screen, or at once
  for a session or run with none. On each, a pending read of what is named here sends nothing, and a failed one
  sends nothing unless what it had read stays drawn: a kept verdict, transcript steps under their error line, or a
  lane's steps under its stream error.
- `read_fallback {path, view, read, reason, user}` is sent once per page view, read and reason
  when a Zero-gated read answers from REST. Reasons are the registry's keys: `no-url`,
  `mint-failed`, `connect-failed`, `skew`, `revoked`, `not-answering`, `hidden`, `no-row`, `withdrawn`,
  `uncut`, `slow` and `mismatch`. The provider's state gives `no-url`, `mint-failed`, `connect-failed`,
  `skew` and `revoked`; the read primitives and the leaderboard hook add `not-answering`, `hidden` (a hidden tab
  whose client has not connected, since 2026-12-12), `no-row` and `withdrawn`, and the leaderboard hook adds `uncut`. An Analyze board adds `mismatch` for its later parts (2026-12-23, STA-1392: they arrived, and for 3 s were not the ones the board on screen names) and, at once, for its first parts (2026-12-24, STA-1544: the live copy still holds them from a build other than the one the status names). Overlay reads (REST answers beside them anyway) report nothing.
  A read kept across a page view reports again for the new one, because the hook runs on every render.
  `slow` is reported when a read's replica delivers nothing within `ZERO_WAIT_DEADLINE_MS` (3 s), at the moment the wait runs out and REST may answer, before REST's answer arrives; `useZeroPendingDeadline` reports it for the read primitives and the leaderboard hook (`zero-leaderboard-page.ts`) reports it for its pages.
- Since 2026-12-01 (STA-130) Settings Profile, API keys and the Repositories list answer from the owner's own rows in Zero (`viewer.profile`, `apiKeys.own`, `repoSources.own`); a fallback names that read. The Repositories page's per-source manifest and import reads stay REST because they ask GitHub, and they are not fallbacks.
- Both beacons go with `navigator.sendBeacon` to the web server's own `POST /api/usage/page-reads`
  (`usage-viewer.ts` names the viewer), which logs the line and calls no API and no database.
  Since 2026-12-04 (STA-228-BEACON) a report the browser refuses to queue (`sendBeacon` returns false, or throws) is sent once more by a plain `fetch` to the same route, without `keepalive`: a keepalive request draws on the in-flight quota that made the browser refuse, so it would fail in that case too. A fallback sent while the page unloads can still be cut off and lost. A failed fallback logs a browser console warning and is not retried, and a report the browser queued is never repeated.
  A malformed beacon is refused (400) and an unsigned one is refused (401). They carry a path, a
  view and the WorkOS user id, never a query string, name or email, for the same 30 days.
- Raw paths are logged, ids included. No chart or script reads the two new tags in this change.

Work in flight and plugin launches are not log facts. Settings > Activity (owner only) reads
them from owner-only Zero projection tables (`activity_in_flight_counts`,
`activity_in_flight_deltas` and 1 ms `activity_launch_buckets`, maintained by database triggers
and `maintain_activity_counts` in `remote-lane-reconcile`, which prunes buckets past 30 days),
falling back to `GET /admin/activity` and `okf/architectures/live-events.md`'s `activity` subject
only when Zero cannot answer (`!fromZero && !zeroPending`).
- `GET /admin/activity` (`routers/activity.py`, `services/activity.py`) counts pending and
  running jobs by kind, and returns `oldest_launch_at` (`min(source.created)`) so an idle
  REST fallback page arms one one-shot boundary refetch instead of keeping expired launches.
- It also counts each `PLUGIN_USE_SOURCES` row's launches and in-flight work. The sources are
  run plugins in `analyses` (an upload has no `agent`), chats in `task_qa_sessions`, and
  `skill2env_generations`, which counts launches made before Skill2Env was removed on 2026-11-21 and has no in-flight work.
- The generated-origin migration adds the task mark and keeps the legacy tables
  readable from Migrate through Deploy. The lineage writer keeps both records in step.
- It returns counts only, never task names, run rows or trajectories. For every other viewer
  the `/runs/active` "no global activity projection" ruling stands.
- The page counts launches over the last 7 or 30 days (folded locally from the 30-day buckets
  when Zero answers, with a one-shot boundary expiry timer); while a REST fallback window read is in flight,
  the previous counts stay dimmed and `aria-busy`; a person whose name lookup failed reads as a dash.

## Optional Zero display replica

`infra/control-plane/dev/zero.tf` defaults the pilot off. Enabling it creates a separate e2-standard-2 in us-east1-b with a 50 GiB SSD and dedicated Cloud SQL IAM identity, and adds `cloudsql.logical_decoding=on` through the database module. Connector enforcement stays REQUIRED; the Node application owns the Cloud SQL connector's Unix-socket adapter for Zero's postgres.js driver. The change needs a reviewed Cloud SQL restart window and a current cost check before applying. The [Zero display sync note](zero-display-sync.md) defines publication and authorization boundaries, and [pilot operations](../../infra/zero/README.md) records deployment and rollback. Production runs it: `dev.auto.tfvars` has set `zero_enabled = true` since 2026-10-19 (#1086).

`infra/control-plane/dev/dev.auto.tfvars` records the explicitly approved pilot enablement and managed Linux image digest. The final plan must be regenerated and reviewed after configuration changes, before merging: Deploy's `terraform` job applies this root on every release (ADR-0028). The enabled pilot's capacity alert emails the existing channel when WAL stays above 3 GiB for five minutes; individual slot retained bytes and consumer backlog require the operator SQL checks.
