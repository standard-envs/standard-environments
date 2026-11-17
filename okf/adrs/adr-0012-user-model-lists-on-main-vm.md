---
type: adr
title: "ADR-0012: Users' CLI Model Lists Are Listed on the Main VM and Stored"
description: "codex, claude-code, agy and cursor model lists come from each user's own sign-in, listed only on the main VM by the CLI its image bakes at the newest release, and stored per user in Cloud SQL; no API process or laptop runs a vendor CLI for a list."
resource: "packages/ge-core/src/ge_core/cli_listing.py"
tags:
  - adr
  - model-catalog
  - credentials
  - harness-versions
  - main-vm
timestamp: "2026-10-11T17:38:32Z"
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
  by: "claude/in-app-plugins"
  at: "2026-10-11T17:38:32Z"
  details: "Attestation only (in-app plugins, 2026-10-11): no text changes; the image stage adds packages/plugins beside the smoke ledger. Earlier: PR 776 review (2026-10-07): decision 3 now says a failed or timed-out relisting keeps the sign-in's newest good list from any release, not only the picked release's. Earlier: Aged list relisting review (2026-10-07): decision 3 adds that age is the sign-in's newest attempt across releases and that a kept list after a failed relisting is stamped checked_at. Earlier: Aged list relisting (2026-10-07): decision 3 now says a read of a good list older than six hours (RELIST_AFTER) returns it and enqueues a fresh listing, and claude-code no longer lists once per sign-in. Earlier: Node 24 (2026-10-05): build_hosted_image._stage_web now also archives .nvmrc and the web image's Node installer and checksum row; this note says nothing about the web image's staging or base, so its body is unchanged. Earlier: Control-plane uid (2026-10-03): the image now creates uid 65532 (ge, /home/ge); decision 4's baked-CLI layer is unchanged and each listing still runs in its own fresh home."
  method: "Searched for the image contents, /app and model lists; nothing it decides changed. Not re-read otherwise. Earlier: PR 776 review (2026-10-07): read that sentence against user_cli_models._kept_list, record_listing and the timed-out path in claim_listings; test_a_failed_relist_at_a_new_release_keeps_the_good_list and test_a_timed_out_relist_keeps_the_list_and_waits red then green; 86 listing tests pass. The rest of the note was not re-read. Earlier: Aged list relisting review (2026-10-07): read the two added sentences against model_catalogs.user_listed_catalog (max last_attempt over entries) and user_cli_models (_checked in record_listing and the timed-out path, last_attempt); test_an_aged_pick_with_a_newer_list_asks_nothing and test_a_failed_relist_waits_out_the_age_again red then green; 84 listing tests pass. The rest of the note was not re-read. Earlier: Aged list relisting (2026-10-07): read decision 3 against model_catalogs.user_listed_catalog (RELIST_AFTER, database_now, _request_listing_now) and user_cli_models.request_listing; test_an_aged_list_is_read_and_relisted_once and test_a_new_release_relists_an_aged_older_list red then green. The rest of the note was not re-read. Earlier: Read the note's build_hosted_image passages; they cover the control-plane image, harbor wheels or backups, not _stage_web. Earlier: Read decision 4 against images/control-plane/Dockerfile: the useradd layer sits before the CLI layer and changes neither the baked releases nor the per-call homes. Earlier: agy base plus --effort (2026-10-02): decision 6 names effort_suffix_pattern as the row field that folds tiered listings; read against cli_listing.parse_tab_separated, model_providers (effort_suffix_pattern, legacy_model_names, the agy row), model_shapes.agy_model_efforts, launch_options.launch_options_for, jobs._refuse_a_tiered_model_without_effort and the membership check, job_env_sql's agy block and migration 2c7d9e1f3a5b, web launch-options.ts, launch-option-controls.tsx and run-setup.ts; probe agy-1.2.14-base-plus-effort.md."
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
   and the version the CLI reported. Since 2026-11-17 an entry also stores `cause`,
   the `ListingCause` check that failed the listing, for reasons that several checks
   can write. A failed relisting that keeps the last good list stores no reason and
   no cause. No reader reads `cause` yet. A write replaces the entry in place. Every
   reader (picker, judges, admission, a laptop in Shared mode) reads these rows.
2. **Only the main VM lists.** The worker's CLI listing consumer, enabled by
   `GE_CLI_MODEL_LISTING_ENABLED` (production only), is the one place a vendor CLI
   or a provider's models API is called for a list. The API builds no catalog source
   for the listed rows, and no laptop or `mise` task installs a vendor CLI.
   cursor-cli lists the same way (2026-11-16): `agent models` for that sign-in,
   stored once under `*` because the account decides the list, not the binary.
   A login is passed as `CURSOR_AUTH_TOKEN` from the file's `accessToken`
   (measured 2026-11-17: a fresh home does not read a Mac keychain, and the
   file alone exits 1 with `Authentication required`). That text, and
   `API key is invalid`, is `credential_unusable`. One invocation may run 90
   seconds: a fresh-home `agent models` took 31.33s on 2026-11-17, and the
   shared 30s cap stored `provider_timeout` before the list was printed.
   A stored `invalid_response` that left no good list, older than 30 seconds,
   is asked again and reads as `listing`. A dead sign-in stays `credential_unusable`.
   (2026-11-17: the launcher showed the failure and refused the harness before
   a card, and its refresh, existed).
3. **A reader asks; the consumer answers.** A read with no entry enqueues a request in
   its own transaction and returns `listing`. A read of a good list older than six
   hours (`RELIST_AFTER`) returns it and enqueues a fresh listing too, so a model a
   provider ships appears without Settings' refresh (2026-10-07: a Claude list from
   Oct 3 never showed Haiku 5.5). Age is the sign-in's newest attempt across releases,
   since the sweep lists only its baked CLI. A failed or timed-out relisting keeps the
   sign-in's newest good list from any release, so one asked under a new release hides
   nothing, and stamps it `checked_at`, so the next request waits another six hours. The sweep leases requests (`FOR UPDATE
   SKIP LOCKED`, 10 minutes, at most two attempts, then `listing_timed_out`). The
   enabled control worker subscribes before its first read and drains durable
   requests at startup and reconnect. A SQL trigger on inserts, deletions and
   `requested` changes wakes `queue:cli-model-listing` on private
   `ge_worker_queues`. Empty queues have no timer; outstanding leases wake at their
   actual earliest expiry, and failed queue operations back off from one second,
   doubling with no ceiling; the next request's notice ends a long wait (the
   `cli-listing-asks` reconcile row that woke it went with PR 35a, 2026-11-17). A refused NOWAIT
   row lock (SQLSTATE 55P03) logs at WARNING and backs off the same way; every other
   failure logs at ERROR with its traceback. The 30-second
   Schedule is removed; stored lists have no periodic TTL scan.
4. **The baked CLI, newest release; a past pick reads the newest list.** The
   control-plane image bakes each CLI listing row's newest release
   (`ge_core/baked_clis.py`, the [harness release catalog](../architectures/harness-release-catalog.md)'s
   rule: newest live release by publish time). The build resolves those releases into
   `baked_clis.toml`, and the image's CLI layer installs them digest-checked and
   version-checked; it is reused until a CLI releases, and that release is baked at
   the next image build (nothing triggers one). The sweep runs that
   CLI and stores the list under the version it reports. A card on a past release
   with no list of its own reads the sign-in's newest list, named by its release;
   Harbor installs the picked release in the trial container. A `models_api` row
   lists per sign-in through its provider's HTTP catalog instead of a CLI: claude-code
   through Anthropic's models API and, since 2026-10-19, grok-build through the Grok
   chat proxy's `/v1/models`. cursor-cli's channel names a version and no linux
   digest, so its listing binary stays the digest-pinned package in
   `pinned_clis.toml` and its list is stored under `*`. A version outside the
   catalog is refused, never listed.
5. **With the user's own sign-in only.** Each run gets a fresh 0700 home holding
   only that credential. A due subscription token is refreshed first under the
   credential's refresh lock (ADR-0008), and a rotated sign-in is written back to
   the vault. A refused refresh stores `credential_unusable` with cause
   `refresh_refused`. Since 2026-11-17 the worker logs one WARNING for each failed
   listing it records. The line names the harness, version, credential, reason, cause
   and exit status, and for a refresh, the error's own message (logged since
   2026-10-23). It never holds token, vault or stderr text. A request whose two
   leases expired, which `claim_listings` records as `listing_timed_out`, logs no
   line. A sign-in's entries are dropped when it is revoked or replaced.
6. **The next CLI is a row.** `LISTING_ROWS` in `ge_core/cli_listing.py` names each
   harness's command, parser, sign-in file and whether it lists per release; a
   provider row's `effort_suffix_pattern` folds a CLI that lists one slug per tier
   into one base with those tiers (agy, 2026-10-02).

## Consequences

- A launcher card, or a first-time sign-in's pick, waits on `listing` (re-read when the
  main VM stores the listing, a `listings:` live event since 2026-11-03; a stall note after
  120 s); a dev stack without the consumer shows that state rather than running a CLI.
- The shared judge picker uses the same live wait and deadline for each
  selected credential, with a retry after the deadline; a pending catalog is not
  reported as a removed model or a rejected credential.
- Between a CLI release and the next image build, a list is labelled with the baked
  release, older than the catalog's newest; the vendor CLIs are exempt from the
  14-day dependency age (principal, 2026-09-30).
- A codex subscription whose run leaves no `models_cache.json` reads
  `credential_unusable` with cause `account_list_failed`. Codex 0.169.1 prints its
  built-in list whenever its fetch of the account's list fails, so that cause does
  not prove the sign-in is dead (2026-11-17). A codex API key lists the CLI's
  bundled catalog, since
  only a subscription fetches a live one.
- agy has a release row since Harbor `b881e89d` (PR #609), whose installer reads
  the picked version and checks its recorded digests.
- A build that cannot resolve a CLI's newest release with a linux build (a registry
  outage) fails rather than baking an older CLI; falling back to a committed pin is
  a structural choice left to the principal.
- `pinned_clis.toml` keeps only the linux rows Beast's classifier installs and each
  CLI's run fields (env, sign-in path, refusal), which the baked rows reuse.
