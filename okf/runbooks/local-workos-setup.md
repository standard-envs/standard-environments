---
type: runbook
title: "Runbook: Local WorkOS Setup"
description: "Configure matching API and web WorkOS settings privately in one developer checkout."
resource: "scripts/setup_local_workos.py"
tags: [runbook, workos, onboarding, local-development]
timestamp: "2026-10-12T02:40:00Z"
verified:
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T18:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): test_jobs_api.py gained a route test for a held Docker job; this note's own text was not changed."
    method: "Dependency-only: not read against the change; named only because a test file it lists changed. The note was not re-read."
    status: unknown
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T04:45:29Z"
    details: "Attestation only (task storage unreachable, 2026-10-12): test_jobs_api.py gains a trial-detail test for an unreachable task store; no WorkOS setup step changes. Earlier: Attestation only (gcpbatch grades in place, 2026-10-12): test_jobs_api.py gains an agent-retry test for sandbox_graded_in_place; no WorkOS setup step changes. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): test_jobs_api.py gains three regrade tests; nothing this note describes changed. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): test_jobs_api.py gains two tests (a named-judge regrade beside several stored credentials, a model-route agent retry with a judge); nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: no note text changes; uv.lock moves only the harbor and harbor-rewardkit git revisions. Earlier: Compute credential review fix (2026-10-07): attestation only. test_jobs_api.py gained two tests and a helper for refusing a compute credential as a named judge; no fixture or sign-in step this runbook describes changed. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): no runbook text changes. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; platform_funded now reads the route's gateway entry, and a test fixture in test_jobs_api.py gained one field; who may spend platform keys is unchanged. Earlier: Attestation only (web dev install before start, 2026-10-06): the web task gains an install step; no claim in this note moves. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): the web task gains a restarting wrapper; no claim in this note moves. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): no runbook text changes; the lock entries it lists as a source moved only for harbor and harbor-rewardkit. Earlier: Own-key routes (2026-10-05): attestation only; test_jobs_api.py gains two own-key tests and its DeepSeek and CheaperInference route assertions now expect the canonical model and the login's entry name, which moves no WorkOS setup claim. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; mise.toml changed the migrator proxy's socket default, not the dev:workos task. Earlier: Attestation only (key-funded gateway name, 2026-10-05): the test_jobs_api.py change adds one test and moves no WorkOS setup claim. Earlier: EC2 lane retired (2026-10-05): attestation only; test_jobs_api.py gains the retired-lane tests and its three EC2 cases now use GCP Batch, which moves no WorkOS setup claim. Earlier: Attestation only (sampling lock, 2026-10-04): the test_jobs_api.py change is one test stub's signature and moves no WorkOS setup claim. Earlier: Attestation only (docs folded into okf, 2026-10-03): the pyproject.toml change is lint configuration and moves no WorkOS setup claim. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: Stored CLI lists, cleanup (2026-10-02): the worktree recipe drops mise run clis and its PATH line, since no laptop runs a vendor CLI; read against baked_clis.py, build_hosted_image.py _stage_clis, the control-plane Dockerfile CLI layer, pinned_clis.py (member rule), adapters/model_catalogs.py, capabilities.py and mise.toml; baked rows resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's window and test_jobs_api.py's stored-list fixtures move no setup step. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no local WorkOS setup step here reads the new switch; read against the diff. Earlier: Attestation only (agy release pins, 2026-10-02): this branch moves only the harbor and harbor-rewardkit entries in uv.lock and adds an agy digest test to test_jobs_api.py; no WorkOS setup step, API-name rule or platform-spend claim here reads either, re-read against both diffs. Earlier: API-name/acceptance follow-up: 21 regressions failed before canonical GE_API_ validation and the bounded acceptance correction; all 207 helper tests passed after. Local OIDC platform spend: seven policy/HTTP regressions failed before the fix; the full policy/jobs API suites passed 229 tests after it, including owner and personal-credential paths. 207 setup tests under the root hermetic pytest configuration and five real-runtime web tests passed, including AuthKit public PKCE callback/refresh and Next dotenv cookie/source loading; ruff, mypy, tsc, eslint and live setup check passed. Live public PKCE sign-in and sign-out with no administrative key passed at localhost:3028, with shared owner identity and credential metadata; database and object-storage readiness passed. Staging localhost:3000/3028 callback and sign-out registrations confirmed on 2026-10-01, preserving hosted defaults."
    method: "Searched the body for trial, storage and test_jobs_api; no setup step reads them. Earlier: Searched the body for graded, sandbox columns, retry and steps; its retry hits are about re-running local setup, unrelated to job retries. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: searched the note for harbor and rewardkit; it names neither. The body was not otherwise re-read. Earlier: Compute credential review fix (2026-10-07): read the test_jobs_api.py hunk; it adds tests only and touches no shared fixture. The runbook's body was not re-read. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): uv.lock moves only the harbor and harbor-rewardkit entries; searched the runbook body for harbor, lock and pin and found no claim about either; the body was not re-read. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; read the platform-spend lines against platform_spend.py; they name no model shape. The body was not otherwise re-read. Earlier: Attestation only (web dev install before start, 2026-10-06): mise.toml's web task now passes the frozen-lockfile install to scripts/web_dev.py as its before command; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001: both still hold, and the note says nothing about installing packages. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): mise.toml's web task now starts pnpm dev through scripts/web_dev.py; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001 against the task: both still hold, since an env change does not move HEAD. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): uv.lock moves only the harbor and harbor-rewardkit entries from 2b214569 to b7a9016d; searched the runbook body for harbor, lock and pin and found no claim about either. Earlier: Own-key routes (2026-10-05): attestation only; searched the body for gateway, route, alias, deepseek, cheaperinference and model name, with no claim about how an own-key route is named. Earlier: No OS temp folder in tooling (2026-10-05): the mise.toml diff is two lines in control-plane:db:proxy; dev:workos is untouched. Earlier: Attestation only (key-funded gateway name, 2026-10-05): test_jobs_api.py gains one test that submits a DeepSeek and a CheaperInference key-funded run and hands the stored config to the runner check; searched the body for ge-ci, byok, deepseek, cheaperinference, gateway, alias, runner, job and credential, with hits only on stored credentials after sign-in, administrative key aliases and the runner publisher, none of which the test touches. Earlier: EC2 lane retired (2026-10-05): attestation only; searched the body for lane, ec2, gcpbatch, sandbox, retry and regrade, with hits only on retrying a failed setup step. Earlier: Attestation only (sampling lock, 2026-10-04): test_jobs_api.py's one change is the owned_alias_facts stub in the CheaperInference self-hosted judge test gaining the hold_sampling keyword; searched the body for jobs, judge, self-hosted, sampling, alias, spend and gateway, with hits only on the owner spend role and administrative key aliases, which the change does not touch. Earlier: Attestation only (docs folded into okf, 2026-10-03): pyproject.toml's one change is ruff's extend-exclude losing docs/spike, deleted with the docs/ tree; searched the body for ruff and exclude and found no claim about either. Earlier: Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; test_jobs_api.py gains agy launch cases; no setup step moves."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T02:40:00Z"
    details: "Attestation only (in-app plugins, 2026-10-11): pyproject.toml's workspace comment names run-analysis beside code-review; no step here depends on it. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): test_jobs_api.py gains three regrade tests; nothing this note describes changed. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): test_jobs_api.py gains two tests (a named-judge regrade beside several stored credentials, a model-route agent retry with a judge); nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: no note text changes; uv.lock moves only the harbor and harbor-rewardkit git revisions. Earlier: Compute credential review fix (2026-10-07): attestation only. test_jobs_api.py gained two tests and a helper for refusing a compute credential as a named judge; no fixture or sign-in step this runbook describes changed. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): no runbook text changes. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; platform_funded now reads the route's gateway entry, and a test fixture in test_jobs_api.py gained one field; who may spend platform keys is unchanged. Earlier: Attestation only (web dev install before start, 2026-10-06): the web task gains an install step; no claim in this note moves. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): the web task gains a restarting wrapper; no claim in this note moves. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): no runbook text changes; the lock entries it lists as a source moved only for harbor and harbor-rewardkit. Earlier: Own-key routes (2026-10-05): attestation only; test_jobs_api.py gains two own-key tests and its DeepSeek and CheaperInference route assertions now expect the canonical model and the login's entry name, which moves no WorkOS setup claim. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; mise.toml changed the migrator proxy's socket default, not the dev:workos task. Earlier: Attestation only (key-funded gateway name, 2026-10-05): the test_jobs_api.py change adds one test and moves no WorkOS setup claim. Earlier: EC2 lane retired (2026-10-05): attestation only; test_jobs_api.py gains the retired-lane tests and its three EC2 cases now use GCP Batch, which moves no WorkOS setup claim. Earlier: Attestation only (sampling lock, 2026-10-04): the test_jobs_api.py change is one test stub's signature and moves no WorkOS setup claim. Earlier: Attestation only (docs folded into okf, 2026-10-03): the pyproject.toml change is lint configuration and moves no WorkOS setup claim. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: Stored CLI lists, cleanup (2026-10-02): the worktree recipe drops mise run clis and its PATH line, since no laptop runs a vendor CLI; read against baked_clis.py, build_hosted_image.py _stage_clis, the control-plane Dockerfile CLI layer, pinned_clis.py (member rule), adapters/model_catalogs.py, capabilities.py and mise.toml; baked rows resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's window and test_jobs_api.py's stored-list fixtures move no setup step. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no local WorkOS setup step here reads the new switch; read against the diff. Earlier: Attestation only (agy release pins, 2026-10-02): this branch moves only the harbor and harbor-rewardkit entries in uv.lock and adds an agy digest test to test_jobs_api.py; no WorkOS setup step, API-name rule or platform-spend claim here reads either, re-read against both diffs. Earlier: API-name/acceptance follow-up: 21 regressions failed before canonical GE_API_ validation and the bounded acceptance correction; all 207 helper tests passed after. Local OIDC platform spend: seven policy/HTTP regressions failed before the fix; the full policy/jobs API suites passed 229 tests after it, including owner and personal-credential paths. 207 setup tests under the root hermetic pytest configuration and five real-runtime web tests passed, including AuthKit public PKCE callback/refresh and Next dotenv cookie/source loading; ruff, mypy, tsc, eslint and live setup check passed. Live public PKCE sign-in and sign-out with no administrative key passed at localhost:3028, with shared owner identity and credential metadata; database and object-storage readiness passed. Staging localhost:3000/3028 callback and sign-out registrations confirmed on 2026-10-01, preserving hosted defaults. Earlier: Attestation only (gcpbatch grades in place, 2026-10-12): test_jobs_api.py gains an agent-retry test for sandbox_graded_in_place; no WorkOS setup step changes. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): test_jobs_api.py gains three regrade tests; nothing this note describes changed. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): test_jobs_api.py gains two tests (a named-judge regrade beside several stored credentials, a model-route agent retry with a judge); nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: no note text changes; uv.lock moves only the harbor and harbor-rewardkit git revisions. Earlier: Compute credential review fix (2026-10-07): attestation only. test_jobs_api.py gained two tests and a helper for refusing a compute credential as a named judge; no fixture or sign-in step this runbook describes changed. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): no runbook text changes. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; platform_funded now reads the route's gateway entry, and a test fixture in test_jobs_api.py gained one field; who may spend platform keys is unchanged. Earlier: Attestation only (web dev install before start, 2026-10-06): the web task gains an install step; no claim in this note moves. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): the web task gains a restarting wrapper; no claim in this note moves. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): no runbook text changes; the lock entries it lists as a source moved only for harbor and harbor-rewardkit. Earlier: Own-key routes (2026-10-05): attestation only; test_jobs_api.py gains two own-key tests and its DeepSeek and CheaperInference route assertions now expect the canonical model and the login's entry name, which moves no WorkOS setup claim. Earlier: No OS temp folder in tooling (2026-10-05): attestation only; mise.toml changed the migrator proxy's socket default, not the dev:workos task. Earlier: Attestation only (key-funded gateway name, 2026-10-05): the test_jobs_api.py change adds one test and moves no WorkOS setup claim. Earlier: EC2 lane retired (2026-10-05): attestation only; test_jobs_api.py gains the retired-lane tests and its three EC2 cases now use GCP Batch, which moves no WorkOS setup claim. Earlier: Attestation only (sampling lock, 2026-10-04): the test_jobs_api.py change is one test stub's signature and moves no WorkOS setup claim. Earlier: Attestation only (docs folded into okf, 2026-10-03): the pyproject.toml change is lint configuration and moves no WorkOS setup claim. Earlier: Restacked on main onto main after store-nothing (2026-10-03): both sides kept; Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: Stored CLI lists, cleanup (2026-10-02): the worktree recipe drops mise run clis and its PATH line, since no laptop runs a vendor CLI; read against baked_clis.py, build_hosted_image.py _stage_clis, the control-plane Dockerfile CLI layer, pinned_clis.py (member rule), adapters/model_catalogs.py, capabilities.py and mise.toml; baked rows resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; config.py's window and test_jobs_api.py's stored-list fixtures move no setup step. Earlier: Attestation only (CLI model listing, 2026-10-02): config.py adds cli_model_listing_enabled, the worker gains the cli-model-listing sweep and credentials.py gains refresh_subscription_credential_if_due and publish_rotated_sign_in; no local WorkOS setup step here reads the new switch; read against the diff. Earlier: Attestation only (agy release pins, 2026-10-02): this branch moves only the harbor and harbor-rewardkit entries in uv.lock and adds an agy digest test to test_jobs_api.py; no WorkOS setup step, API-name rule or platform-spend claim here reads either, re-read against both diffs. Earlier: API-name/acceptance follow-up: 21 regressions failed before canonical GE_API_ validation and the bounded acceptance correction; all 207 helper tests passed after. Local OIDC platform spend: seven policy/HTTP regressions failed before the fix; the full policy/jobs API suites passed 229 tests after it, including owner and personal-credential paths. 207 setup tests under the root hermetic pytest configuration and five real-runtime web tests passed, including AuthKit public PKCE callback/refresh and Next dotenv cookie/source loading; ruff, mypy, tsc, eslint and live setup check passed. Live public PKCE sign-in and sign-out with no administrative key passed at localhost:3028, with shared owner identity and credential metadata; database and object-storage readiness passed. Staging localhost:3000/3028 callback and sign-out registrations confirmed on 2026-10-01, preserving hosted defaults."
    method: "Searched the body for pyproject, workspace and plugins: no passage names that comment. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: searched the note for harbor and rewardkit; it names neither. The body was not otherwise re-read. Earlier: Compute credential review fix (2026-10-07): read the test_jobs_api.py hunk; it adds tests only and touches no shared fixture. The runbook's body was not re-read. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): uv.lock moves only the harbor and harbor-rewardkit entries; searched the runbook body for harbor, lock and pin and found no claim about either; the body was not re-read. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; read the platform-spend lines against platform_spend.py; they name no model shape. The body was not otherwise re-read. Earlier: Attestation only (web dev install before start, 2026-10-06): mise.toml's web task now passes the frozen-lockfile install to scripts/web_dev.py as its before command; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001: both still hold, and the note says nothing about installing packages. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): mise.toml's web task now starts pnpm dev through scripts/web_dev.py; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001 against the task: both still hold, since an env change does not move HEAD. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): uv.lock moves only the harbor and harbor-rewardkit entries from 2b214569 to b7a9016d; searched the runbook body for harbor, lock and pin and found no claim about either. Earlier: Own-key routes (2026-10-05): attestation only; searched the body for gateway, route, alias, deepseek, cheaperinference and model name, with no claim about how an own-key route is named. Earlier: No OS temp folder in tooling (2026-10-05): the mise.toml diff is two lines in control-plane:db:proxy; dev:workos is untouched. Earlier: Attestation only (key-funded gateway name, 2026-10-05): test_jobs_api.py gains one test that submits a DeepSeek and a CheaperInference key-funded run and hands the stored config to the runner check; searched the body for ge-ci, byok, deepseek, cheaperinference, gateway, alias, runner, job and credential, with hits only on stored credentials after sign-in, administrative key aliases and the runner publisher, none of which the test touches. Earlier: EC2 lane retired (2026-10-05): attestation only; searched the body for lane, ec2, gcpbatch, sandbox, retry and regrade, with hits only on retrying a failed setup step. Earlier: Attestation only (sampling lock, 2026-10-04): test_jobs_api.py's one change is the owned_alias_facts stub in the CheaperInference self-hosted judge test gaining the hold_sampling keyword; searched the body for jobs, judge, self-hosted, sampling, alias, spend and gateway, with hits only on the owner spend role and administrative key aliases, which the change does not touch. Earlier: Attestation only (docs folded into okf, 2026-10-03): pyproject.toml's one change is ruff's extend-exclude losing docs/spike, deleted with the docs/ tree; searched the body for ruff and exclude and found no claim about either. Earlier: Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; test_jobs_api.py gains agy launch cases; no setup step moves. Earlier: Searched the body for graded, sandbox columns, retry and steps; its retry hits are about re-running local setup, unrelated to job retries. Earlier: Attestation only (Regrade route, symlinks, messages (2026-10-10)): searched the body for tree_digest, symlink, regrade, retry-grading, gateway route, no longer served and CATALOG_FRESH; no claim rests on the changed code. Not re-read otherwise. Earlier: Attestation only (regrade judge-only credential, 2026-10-10): searched the body for regrade, retry-grading, requestErrorDetail, error detail and credential selection; no claim rests on the changed code. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Pin move 056edc7f (2026-10-09): Attestation only: searched the note for harbor and rewardkit; it names neither. The body was not otherwise re-read. Earlier: Compute credential review fix (2026-10-07): read the test_jobs_api.py hunk; it adds tests only and touches no shared fixture. The runbook's body was not re-read. Earlier: Attestation only (Harbor pin 66d96fd4, 2026-10-07): uv.lock moves only the harbor and harbor-rewardkit entries; searched the runbook body for harbor, lock and pin and found no claim about either; the body was not re-read. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: Attestation only (self-hosted names, 2026-10-06): no note text changes; read the platform-spend lines against platform_spend.py; they name no model shape. The body was not otherwise re-read. Earlier: Attestation only (web dev install before start, 2026-10-06): mise.toml's web task now passes the frozen-lockfile install to scripts/web_dev.py as its before command; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001: both still hold, and the note says nothing about installing packages. Earlier: Attestation only (web dev restart on HEAD move, 2026-10-06): mise.toml's web task now starts pnpm dev through scripts/web_dev.py; read this note's passage on restarting Next.js after configuration and on the web task pinning its API URL to port 8001 against the task: both still hold, since an env change does not move HEAD. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Attestation only (Harbor pin b7a9016d, 2026-10-06): uv.lock moves only the harbor and harbor-rewardkit entries from 2b214569 to b7a9016d; searched the runbook body for harbor, lock and pin and found no claim about either. Earlier: Own-key routes (2026-10-05): attestation only; searched the body for gateway, route, alias, deepseek, cheaperinference and model name, with no claim about how an own-key route is named. Earlier: No OS temp folder in tooling (2026-10-05): the mise.toml diff is two lines in control-plane:db:proxy; dev:workos is untouched. Earlier: Attestation only (key-funded gateway name, 2026-10-05): test_jobs_api.py gains one test that submits a DeepSeek and a CheaperInference key-funded run and hands the stored config to the runner check; searched the body for ge-ci, byok, deepseek, cheaperinference, gateway, alias, runner, job and credential, with hits only on stored credentials after sign-in, administrative key aliases and the runner publisher, none of which the test touches. Earlier: EC2 lane retired (2026-10-05): attestation only; searched the body for lane, ec2, gcpbatch, sandbox, retry and regrade, with hits only on retrying a failed setup step. Earlier: Attestation only (sampling lock, 2026-10-04): test_jobs_api.py's one change is the owned_alias_facts stub in the CheaperInference self-hosted judge test gaining the hold_sampling keyword; searched the body for jobs, judge, self-hosted, sampling, alias, spend and gateway, with hits only on the owner spend role and administrative key aliases, which the change does not touch. Earlier: Attestation only (docs folded into okf, 2026-10-03): pyproject.toml's one change is ruff's extend-exclude losing docs/spike, deleted with the docs/ tree; searched the body for ruff and exclude and found no claim about either. Earlier: Attestation only (GPU tasks, 2026-10-02): test_jobs_api.py gains one gcpbatch submit test (sandbox_gpus round trip) and one assertion in the remote regrade test, both on the existing dev-contributor fixtures; searched the body for dev-header fixtures, the owner funding exemption and OIDC, and nothing this note documents changed. Earlier: U9 (2026-10-02): searched the body for the batch bucket, batch_cas, sha256/, GE_CODE_STORE, wheels, tree location and configured_content_stores; hits only on unrelated ge-batch-vpc / image-family names; nothing this note decides changed. Earlier: Attestation only (agy base plus --effort, 2026-10-02): the agy provider row gains effort_suffix_pattern, effort_agent_kwarg and its efforts binding, agy_model_efforts admits a tiered family's base, and the schema head moves to 2c7d9e1f3a5b; test_jobs_api.py gains agy launch cases; no setup step moves."
    status: pass
sources:
  - resource: "services/api/src/ge_api/services/owner_key_spend.py"
  - resource: "services/api/tests/test_owner_key_spend.py"
  - resource: "services/api/tests/test_jobs_api.py"
  - resource: "scripts/setup_local_workos.py"
  - resource: "mise.toml"
  - resource: "pyproject.toml"
  - resource: "uv.lock"
  - resource: "packages/ge-core/tests/test_setup_local_workos_script.py"
  - resource: "web/src/lib/auth-config.ts"
  - resource: "web/src/lib/workos-public-client.test.ts"
  - resource: "web/vitest.config.mts"
  - resource: "https://github.com/workos/workos-node#public-client-mode-browsermobilecli"
  - resource: "packages/ge-core/src/ge_core/config.py"
  - resource: "services/api/src/ge_api/settings.py"
  - resource: "https://github.com/workos/authkit-nextjs/blob/main/README.md"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
---

# Runbook: Local WorkOS Setup

Run `mise run dev:workos` to configure public-client WorkOS authentication in
one local checkout. (`mise.toml` also pins Terraform 1.16.4 for the `infra/` roots; this task does not call it.) It writes auth settings to the root `.env` and
`web/.env.local`, with permissions `0600`. Existing infrastructure settings
stay in place. The helper accepts only local environments and HTTP loopback
origins matching the IPv4 launch commands. API and web need different ports;
IPv6 loopback origins are refused. The default API origin is
`http://127.0.0.1:8001`; a custom API `localhost` flag is normalized to
`127.0.0.1` to avoid Node fetch depending on DNS family order. Check requires
that explicit IPv4 API address. Public PKCE sign-in and refresh require no administrative API key.

## Before setup

Ask the owner for repository access, your own WorkOS invitation, and the
existing staging application's public client ID. The 2026-12-11 cutover puts the
hosted app on WorkOS Production at `app.standardenvs.com`; new or unmapped users
have separate Staging and Production GE accounts in the shared database. Before
cutover, the owner maps reviewed Production subjects to existing hosted accounts
with `uv run python services/api/scripts/migrate_workos_identities.py reviewed-mapping.json --apply` as described in
[Explicit owner mapping](workos-identity-lifecycle.md#explicit-owner-mapping),
keeping their Staging and Production identities on the same GE account.
Developers' model API keys and OAuth tokens belong in **Settings → Credentials**
after sign-in.
Local OIDC users need the owner role to spend the owner's model keys. Developers
launch with their own provider credentials; only local `dev_header` fixtures
retain the laptop spend exemption.

The shared staging server API key is owner-only. It can manage WorkOS
invitations directly; GE's Owner-only invitation routes, loopback URLs and
`0600` file permissions do not restrict a key holder's WorkOS authority.
Do not distribute that key as contributor onboarding material. Public setup
and check refuse a nonempty `WORKOS_API_KEY` in either env file or the shell;
remove that assignment and unset the export before retrying.
Case-variant API and auth setting names are refused in every source, including
API database exports and administrative key aliases that Python's
case-insensitive settings would otherwise accept.

Create a regular root `.env` with the owner-supplied database, Cloud SQL, GCS,
KMS vault and local Temporal settings. Configure approved GCP ADC/IAM access
separately. Give each worker checkout its own `GE_DEPLOYMENT_NAME`. The helper
does not provision infrastructure, grant IAM access, or validate database and
vault connectivity. It requires a literal, nonempty `GE_API_DATABASE_URL`;
`${...}` interpolation is refused because the API expands it before loading
settings. Ask the owner for the complete URL through private tooling.

Use `web/.env.local` as the only web dev env file. Setup/check refuse
`web/.env.development.local`, `web/.env.development` and `web/.env`, which Next
also loads and which can override or supplement the helper's configuration.
Consolidate reviewed values into `.env.local` before retrying. The helper never
deletes those files or copies their values.

Do not symlink either env file or the web directory to another checkout.
The helper refuses symlinks,
malformed env files, case-insensitive root duplicates or non-uppercase GE
aliases, aggregate `GE_IDENTITY` settings, mismatched existing WorkOS client
IDs, and exported variables that disagree with file settings. Unset a reported
export before retrying; process exports take precedence over env files. Use
uppercase `GE_IDENTITY__...` leaf settings and unset aggregate or case-variant
identity exports, matching Python settings parsing.

On 2026-10-01 the owner approved and registered these staging URLs in WorkOS,
preserving the hosted defaults and invite-only access:

- Callback: `http://localhost:3000/auth/callback`
- Sign-out: `http://localhost:3000/auth/signed-out`
- Validation callback: `http://localhost:3028/auth/callback`
- Validation sign-out: `http://localhost:3028/auth/signed-out`

Keep the hosted initiate-login URL at its `/auth/start`. Accept an invitation
through that hosted app, then sign in from the local app. Custom ports require
matching callback and sign-out registrations. Open the browser at the exact
configured host; `localhost` and `127.0.0.1` have different cookie origins.

## Configure and verify

The workspace also packages Skill2Env's upstream Dockerfile, license and notices
inside `ge_core.plugins.skill2env`. Those package resources do not supply a login;
local conversion uses the owner's saved native credential after normal sign-in.

From the checkout root:

```bash
mise run dev:workos -- --client-id <owner-provided-client-id>
mise run dev:workos -- --check
```

The default uses AuthKit's existing sealed PKCE verifier for authorization,
code exchange and session refresh. It writes `WORKOS_API_KEY=''` to keep the
Node SDK in public-client mode. No server API key is requested or copied.

An owner who needs administrative server-key mode can explicitly pass
`--owner-api-key` and either supply a private `--key-file` (current user owned,
permissions `0600`), export the key through private tooling, or use the hidden
prompt. That mode never silently adopts a key already stored in the web file.
Pass `--owner-api-key --check` to check it. Do not give contributors the key.
If the root already has an active backend administrative key, it must match
the supplied staging web key. The helper does not provision backend keys;
an absent or empty root key leaves local invitation administration unconfigured.

Setup switches this checkout from `dev_header` to `oidc`. It generates a cookie
password if none exists and preserves an existing valid password on repeat
runs. Passwords must have at least 32 characters using letters, digits,
`_`, `-`, `+`, `/` or `=`. This supports base64 and URL-safe generated secrets
as literal bytes in both Python and Next dotenv loaders. Interpolation,
quotes, backslashes and whitespace are refused; replace an unsupported
existing password through private local tooling before retrying.
It sets `WORKOS_COOKIE_MAX_AGE=28800` (eight hours) when absent, preserves
a valid shorter duration, and refuses values outside 1..28800 seconds. It never copies provider credentials. It changes only the checkout
where it is invoked.
Both env files are staged before replacement; if the second write fails, the
first is restored only while it still contains the helper-written bytes.
Rollback leaves a changed, deleted or symlinked destination alone. After a
failed setup, inspect both env files before retrying. Temporary files have
private permissions and ignored names.
`--check` reads both files without writing or printing configuration values.

Setup derives `GE_IDENTITY__OIDC_ISSUER` as
`https://api.workos.com/user_management/<client-id>`, matching the deployed
staging application. It refuses a different existing issuer because GE
identity mappings include the exact issuer. Leave `GE_IDENTITY__OIDC_AUDIENCE`
unset for this staging application. Setup and check refuse it in either env
file or the shell, including empty assignments; remove the assignment and
unset the exported variable before retrying.

The check verifies local auth settings, matching client IDs and issuer,
the absence of administrative keys (or staging key shape in owner mode),
literal cookie password grammar, length and lifetime, callback origin,
distinct IPv4 server ports, exported-variable consistency,
the absence of alternate Next dev env files, and file permissions.
It does not contact WorkOS, prove that a key belongs to
the client, or check registered dashboard URLs. In owner mode, use a key from
the same staging environment as the client ID
and keep its administrative authority owner-only.

Restart the API and Next.js after configuration; the web embeds auth mode in
its client bundle at startup/build time. For the default ports, use
`mise run dev` and `mise run web` in separate terminals. For a worktree using
other ports:

```bash
mise run dev:workos -- --client-id <owner-provided-client-id> \
  --web-origin http://localhost:3117 --api-origin http://127.0.0.1:8117
uv run uvicorn ge_api.main:app --host 127.0.0.1 --port 8117 --reload
# In a separate terminal:
cd web
pnpm dev --port 3117
```

The `mise run web` task pins its API URL to port `8001`; use the explicit
command above for a different pair. Follow the
[worktree runbook](isolated-worktree-dev-stack.md) for CORS and trial services.
Do not run migrations against the shared database as part of auth setup.

For trials, `mise run worker` loads the checkout's `.env` and maps
`GE_RUNNER_ADMISSION_PRIVATE_KEY_FILE` into the worker's admission signing setting.
API and catalog processes use public publication trust. Local runner-image
preparation uses the [production publisher connection](../../infra/runner-builder/README.md#local-development-uses-the-production-publisher),
while local job workflows remain on local Temporal.

Open the chosen local origin, sign in, and confirm the account identity and
Settings access. Check that it is the same account used on the hosted app,
register personal model credentials, and verify sign-out. First login does not automatically
adopt `dev-admin` credentials; existing approved identity mappings are honored. Follow the
[foundation runbook](workos-auth-foundation.md) for account roles and auth flow.

## Verification status

The synthetic helper tests cover private writes, preserved infrastructure,
repeat setup, check-mode refusals, custom ports, env parsing, key redaction,
client/issuer mismatches, stale or empty file/shell audiences, exported
overrides, cookie interpolation/grammar, cookie lifetime bounds, distinct IPv4
server ports and settings casing/aggregate boundaries, symlink refusal,
and rollback
after a partial write.
Source-boundary regressions load actual `ApiSettings` and prove an
interpolated required URL becomes empty, reject mismatched owner backend keys,
and preserve concurrent root edits during rollback. A real Next
`loadEnvConfig` test verifies its dev-file precedence and stale higher-priority
auth values; setup/check refuse the alternate sources before either file changes.
On 2026-10-01 the owner signed in through the staging Google login at
`http://localhost:3028`, reached `/benchmarks`, and opened Settings. The account
matched the existing shared owner mapping and showed 10 credential metadata
rows. API readiness reported healthy database and object storage. Sign-out
returned to `http://localhost:3028/auth/signed-out`.

This acceptance used a dedicated worktree on API port `8028` and web port `3028`.
The main checkout's existing dev-header stack was unchanged. Each new developer
must still verify their own invited identity and register their own provider
credentials.

On 2026-10-01, after public setup with API port 8028/web port 3028 and a cold
Next.js restart, the owner completed a new PKCE sign-in without a WorkOS API
key. The callback opened `/benchmarks`, Settings returned ten credential
metadata rows for the existing shared account, database/object-storage readiness
passed, and sign-out returned the local `/auth/signed-out` route. Both env files
were `0600`; the web API key was empty and no backend/admin key was supplied.
The real AuthKit transport regression exercises its sealed PKCE callback and
refresh with the installed Node SDK, verifies neither request sends
`client_secret` or an Authorization header, and proves invitation creation is
rejected before any HTTP request when no API key is available. Since the move to
AuthKit 4.5.0 on 2026-11-06, both steps check the access token's signature against
the client's JWKS, so the regression signs a real RS256 token and serves its key on loopback.
The Next dotenv regression confirms that a quoted interpolation placeholder
expands to an empty password and that supported base64/URL-safe passwords
retain their exact bytes. Setup refuses that placeholder before either env
file changes. Python settings regressions confirm case-variant root and shell
administrative aliases reach `ApiSettings`, then require setup/check to refuse
them.
