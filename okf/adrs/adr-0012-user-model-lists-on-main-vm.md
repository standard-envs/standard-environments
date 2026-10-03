---
type: adr
title: "ADR-0012: Users' CLI Model Lists Are Listed on the Main VM and Stored"
description: "codex, claude-code and agy model lists come from each user's own sign-in, listed only on the main VM by the CLI its image bakes at the newest release, and stored per user in Cloud SQL; no API process or laptop runs a vendor CLI for a list."
resource: "packages/ge-core/src/ge_core/cli_listing.py"
tags:
  - adr
  - model-catalog
  - credentials
  - harness-versions
  - main-vm
timestamp: "2026-10-02T15:00:00Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/cli_listing.py"
  - "services/worker/src/ge_worker/cli_model_listing.py"
  - "services/api/src/ge_api/services/user_cli_models.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/db/tables/user_cli_models.py"
  - "services/api/migrations/versions/20261001_user_cli_models.py"
  - "packages/ge-core/src/ge_core/baked_clis.py"
  - "scripts/build_hosted_image.py"
  - "images/control-plane/Dockerfile"
verified:
  by: "claude/cli-model-lists"
  at: "2026-10-02T15:00:00Z"
  method: "agy base plus --effort (2026-10-02): decision 6 names effort_suffix_pattern as the row field that folds tiered listings; read against cli_listing.parse_tab_separated, model_providers (effort_suffix_pattern, legacy_model_names, the agy row), model_shapes.agy_model_efforts, launch_options.launch_options_for, jobs._refuse_a_tiered_model_without_effort and the membership check, job_env_sql's agy block and migration 2c7d9e1f3a5b, web launch-options.ts, launch-option-controls.tsx and run-setup.ts; probe agy-1.2.14-base-plus-effort.md."
  details: "Earlier: Written with the stack (2026-10-02, plan revision of the same day): each decision read against cli_listing.py (LISTING_ROWS, baked_binary, list_with_cli, list_anthropic_models), baked_clis.py (baked_rows, newest_release), build_hosted_image.py _stage_clis and the control-plane Dockerfile CLI layer, cli_model_listing.py (run_listing_sweep, _refresh_lock), user_cli_models.py (request_listing, claim_listings, record_listing, request_relisting, drop_credential_listings), model_catalogs.py (listing_key, user_listed_catalog) and adapters/model_catalogs.py build_model_catalog_service; the baked rows were resolved live (codex 0.160.0, agy 1.2.14) and installed and version-checked in the linux/amd64 control-plane image."
  status: pass
stale_after: "2027-04-01"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/harness-release-catalog.md"
  - "okf/adrs/adr-0008-platform-owned-subscription-refresh.md"
  - "okf/adrs/adr-0011-main-vm-hosting.md"
  - "okf/runbooks/worker-loop.md"
depends_on:
  - "okf/architectures/harness-release-catalog.md"
covers:
  - "packages/ge-core/src/ge_core/cli_listing.py"
  - "services/api/src/ge_api/services/user_cli_models.py"
  - "services/api/src/ge_api/db/tables/user_cli_models.py"
  - "services/api/migrations/versions/20261001_user_cli_models.py"
  - "services/worker/src/ge_worker/cli_model_listing.py"
  - "packages/ge-core/src/ge_core/baked_clis.py"
---

# ADR-0012: Users' CLI Model Lists Are Listed on the Main VM and Stored

## Context

Until 2026-10-01 the codex and agy lists ran their vendor CLI inside whatever
process served the API (`CodexCliCatalog`, `AgyCliCatalog`), from binaries pinned
for linux and darwin and installed on laptops by `mise run clis`. A laptop stack ran
a Mac-native agy, which raised a macOS keychain dialog. Lists ignored the release a
launcher card picked, were recomputed per request and cached per process, so a
laptop and the VM could not share a result. agy had no release catalog at all.
A first design (2026-10-01) installed every picked release into a per-version store
on the VM's disk; the principal's revision of 2026-10-02 replaced it, because the VM
keeps no state on its host and Harbor already installs the picked release per trial.

## Decision

1. **A list is a stored fact.** Cloud SQL `user_cli_models` holds one row per
   `(user_id, harness)`. Its `versions` JSONB maps a release (`*` for an
   unversioned list) to each sign-in's entry: models, failure reason, `listed_at`
   and the version the CLI reported. A write replaces the entry in place. Every
   reader (picker, judges, admission, a laptop in Shared mode) reads these rows.
2. **Only the main VM lists.** The worker's `cli-model-listing` sweep, enabled by
   `GE_CLI_MODEL_LISTING_ENABLED` (production only), is the one place a vendor CLI
   or Anthropic's models API is called for a list. The API builds no catalog source
   for the three rows, and no laptop or `mise` task installs a vendor CLI.
3. **A reader asks; the sweep answers.** A read with no entry enqueues a request in
   its own transaction and returns `listing`. The sweep leases requests (`FOR UPDATE
   SKIP LOCKED`, 10 minutes, at most two attempts, then `listing_timed_out`).
4. **The baked CLI, newest release; a past pick reads the newest list.** The
   control-plane image bakes each CLI listing row's newest release
   (`ge_core/baked_clis.py`, the [harness release catalog](../architectures/harness-release-catalog.md)'s
   rule: newest live release by publish time). The build resolves those releases into
   `baked_clis.toml`, and the image's CLI layer installs them digest-checked and
   version-checked; it is reused until a CLI releases, and that release is baked at
   the next image build (nothing triggers one). The sweep runs that
   CLI and stores the list under the version it reports. A card on a past release
   with no list of its own reads the sign-in's newest list, named by its release;
   Harbor installs the picked release in the trial container. claude-code lists once
   per sign-in through Anthropic's models API. A version outside the catalog is
   refused, never listed.
5. **With the user's own sign-in only.** Each run gets a fresh 0700 home holding
   only that credential. A due subscription token is refreshed first under the
   credential's refresh lock (ADR-0008), and a rotated sign-in is written back to
   the vault. A sign-in's entries are dropped when it is revoked or replaced.
6. **The next CLI is a row.** `LISTING_ROWS` in `ge_core/cli_listing.py` names each
   harness's command, parser, sign-in file and whether it lists per release; a
   provider row's `effort_suffix_pattern` folds a CLI that lists one slug per tier
   into one base with those tiers (agy, 2026-10-02).

## Consequences

- A launcher card, or a first-time sign-in's pick, waits on `listing` (polled every
  3 s, then a stall note after 120 s); a dev stack without the sweep shows that state
  rather than running a CLI.
- Between a CLI release and the next image build, a list is labelled with the baked
  release, older than the catalog's newest; the vendor CLIs are exempt from the
  14-day dependency age (principal, 2026-09-30).
- A codex subscription whose run leaves no `models_cache.json` reads
  `credential_unusable`. A codex API key lists the CLI's bundled catalog, since
  only a subscription fetches a live one.
- agy has a release row since Harbor `b881e89d` (PR #609), whose installer reads
  the picked version and checks its recorded digests.
- A build that cannot resolve a CLI's newest release with a linux build (a registry
  outage) fails rather than baking an older CLI; falling back to a committed pin is
  a structural choice left to the principal.
- `pinned_clis.toml` keeps only the linux rows Beast's classifier installs and each
  CLI's run fields (env, sign-in path, refusal), which the baked rows reuse.
