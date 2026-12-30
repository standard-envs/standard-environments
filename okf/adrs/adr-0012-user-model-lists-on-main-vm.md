---
type: adr
title: "ADR-0012: Users' CLI Model Lists Are Listed on the Main VM and Stored"
description: "codex, claude-code, agy, cursor, grok and muse model lists come from each user's own sign-in and are stored per user; the main VM lists for Cloud SQL, and an isolated development database uses its own worker."
resource: "packages/ge-core/src/ge_core/cli_listing.py"
tags:
  - adr
  - model-catalog
  - credentials
  - harness-versions
  - main-vm
timestamp: "2026-12-14T00:59:32Z"
status: stable
sources:
  - "packages/ge-core/src/ge_core/cli_listing.py"
  - "services/worker/src/ge_worker/cli_model_listing.py"
  - "services/api/src/ge_api/services/user_cli_models.py"
  - "services/api/src/ge_api/services/model_catalogs.py"
  - "services/api/src/ge_api/db/tables/user_cli_models.py"
  - "services/api/migrations/versions/20261001_user_cli_models.py"
  - "services/api/migrations/versions/20261117_user_cli_model_groups.py"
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
  - "services/api/migrations/versions/20261117_user_cli_model_groups.py"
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

1. **A list is a stored fact, one per group.** Cloud SQL `user_cli_models` holds one
   row per `(user_id, harness)`. Its `versions` JSONB maps a release (`*` for an
   unversioned list) to entries per credential group. CLI rows share an entry by
   credential kind (2026-11-17, the principal: "I can have four OpenAI keys. I don't
   need to query it four times"); the direct models-API rows instead keep one entry
   per API key because different keys can see different models. No plan or
   organization splits a group. An entry holds the
   models, failure reason, `cause`, `listed_at`, the version the CLI reported,
   `listed_with` (the sign-in that listed it) and `unusable` (the group's sign-ins
   whose own listing was refused). `cause` is the `ListingCause` check that failed
   the listing, for reasons that several checks can write; no reader reads it yet.
   A failed listing that keeps the group's good list leaves its models as they are
   and adds `checked_at`. Since 2026-11-18 it also adds `checked_version`, the
   version the failure was recorded at: the release the CLI reported, else the one
   the listing was asked under, and `*` for an unversioned list. It also sets
   `unusable` to the group's refusals in force, because that list is now the
   group's newest try. A new refusal dirties the owner's picker marker in the
   same transaction, withdrawing the previous cards until the rebuild (STA-1917).
   A write replaces the entry in place. Every reader (picker, judges, admission, a
   laptop in Shared mode) reads these rows. Migration `5d3a9e1c7b42` folded the
   per-sign-in entries into groups: per release and kind it keeps the newest good
   entry, a failure only for a kind with no good list (its newest failure that is
   not a refusal, as the sweep stores, else a refusal), and puts each live sign-in
   whose own newest entry was `credential_unusable` in `unusable`. It keeps no
   refusal for a kind whose other releases hold a failure that is not a refusal,
   since a read falls back to the group's newest entry, which would give that
   refusal to sign-ins never refused (2026-11-18). Its downgrade
   puts each good list back under its `listed_with` and drops failures; where an outgoing
   worker left both shapes at one release during the deploy, it keeps the later
   `listed_at` (2026-11-19). The upgrade
   keeps the queued requests, which the claim folds into their groups (2026-11-18);
   the downgrade drops them, since main reads only per-sign-in requests.
   T14b moves an attributable direct-provider kind entry to its live `listed_with`
   key; other keys wait for their own listing. It keeps requests, including old
   kind-wide requests, which a new claim expands to the named keys or to all live
   keys when none was named. Old per-sign-in asks cannot merge into another key's
   request, and the start pass recognizes old pending asks before queueing a new one.
   An old writer's extra asked keys on a per-key request become separate requests.
   Each live key's refusal moves without another key's models or listing metadata.
   A definite per-key result takes precedence over the shared entry in both directions;
   an explicit own refusal remains a verdict after a transient timeout. A shared check
   time cannot date an individual refusal. Where such a result already
   exists, upgrade retains the ignored shared entry so the start pass can re-ask a key
   whose own try is older. An outgoing old writer can leave the same entry during deploy.
   Downgrade restores the newest good live list and each key's authoritative refusal.
   A retryable provider failure remains visible while the drain retries and after
   it gives up, unless a later attempt crashes without a saved list, which shows
   `listing_timed_out`; a later Refresh can try again. With no saved models, a new
   request after the failure reads `listing` until its attempt records a result.
2. **The main VM maintains shared stored lists.** Its CLI listing consumer, enabled by
   `GE_CLI_MODEL_LISTING_ENABLED` (production only), runs vendor CLIs or calls a
   provider's models API. An isolated local `ge_test_dev_<user>` database runs its own
   consumer; local stacks using a shared database do not. Gateway-only keys get a mandatory provider check at save;
   paid admission checks separately. Page reads use the key's stored direct-provider
   list without a page-time provider call, including each OpenRouter key's
   account list (STA-230). Its public catalog remains in `platform_catalogs`;
   admission forces the caller's key live. The sweep uses the configured direct
   gateway once per claim rather than its public catalog; the credential
   reference uses the row's derived health, so an expired key is not sent.
   Credential-list responses identify a
   configured live account read separately from a stored or unknown source; this
   describes read mode, not whether a retry is queued. A later-issued successful live roster clears an older held failure and asks for the full account list once; a fresh full list stays available while that refresh runs. Reopening run setup also retries a live list. A newer roster request cancels an older in-flight credential read, while an older roster response cannot clear a newer credential result. An account model keeps the bare or qualified ID the roster already offered.
   No laptop or `mise` task installs a vendor CLI.
   An HTTP catalog response containing the credential sent to the provider is
   rejected as `invalid_response` before any of its models can be stored.
   The shared catalog enumerator also rejects any model containing the supplied
   sign-in before serialization, including when an adapter did not reject its response.
   cursor-cli lists the same way (2026-11-16): `agent models` for that sign-in,
   stored once under `*` because the account decides the list, not the binary.
   A login is passed as `CURSOR_AUTH_TOKEN` from the file's `accessToken`
   (measured 2026-11-17: a fresh home does not read a Mac keychain, and the
   file alone exits 1 with `Authentication required`). That text, and
   `API key is invalid`, is `credential_unusable`. One invocation may run 90
   seconds: a fresh-home `agent models` took 31.33s on 2026-11-17, and the
   shared 30s cap stored `provider_timeout` before the list was printed.
3. **Four events ask for a listing; a read never does.** Since 2026-11-17 no read
   queues a listing (the principal: "Allow them to refresh it when they want from
   their settings so it doesn't do it every time"). A group with no entry, or with a
   failed entry while it is queued, reads `listing`. A request names a group, the
   sign-ins it was asked through (`asked`) and a release, and a second ask joins the
   group's waiting request. Four things queue one. Registering a sign-in, or
   replacing its secret, queues each group it joins (for a gateway-only key such as
   `cheaperinference` or `deepseek`, registration's mandatory live catalog check
   stores its `*` group list directly instead of queueing a second listing,
   2026-11-19). A direct store removes the matching waiting or leased request, so
   an older worker claim cannot overwrite that list; group locks use harness order.
   When a successful save meets an old all-key request, it leaves an explicit ask
   for the other live keys and removes the request when none remain.
   The platform's token refresh
   and a CLI's own rotation do not. Settings' Refresh models
   (`POST /settings/credentials/{id}/models/refresh`) queues each group of a live
   sign-in at the group's newest listed release, else the newest cataloged one. The
   consumer's start pass queues each group with a live sign-in and no entry at the
   version this host's baked CLI reports, a group never listed included, and a
   group whose good list lacks a catalog field the provider binds (`context_windows`
   on grok-build, its models carrying no key) and that field is in no
   `tried_catalog_fields` it recorded, so one attempt covers every field. For
   public-catalog providers it also requests every already-listed live key
   unless its request is pending or it was tried since this start pass began
   (stamped once by the database clock and kept across retries);
   the last good account list remains selectable. It runs
   beside the drains, so none waits on it, and retries from one second, doubling with
   no ceiling, until it passes once; a baked CLI that reports no version fails it
   after the other CLIs' groups are queued (2026-11-18). It queues every group in
   one transaction, so an API write to a row it holds waits for that commit: 3,000
   users with a live key took 3.6 to 5.6 s on local Postgres (2026-11-18). A
   non-retryable failure counts as a try, as does a kept list whose `checked_version`
   names that baked release. The newest try for that release decides; a newer check
   for another release does not change it. A group refusal counts only if its
   `unusable` set covers every live sign-in, so the start pass can list an untried sign-in
   after migration. The sweep
   tries a direct-provider key only for its own per-key group; for a shared CLI it
   tries the asked sign-ins first, then `listed_with`, then the group's other live
   sign-ins, newest first, and those in `unusable` last, and stops at the first good
   list. A refused sign-in joins `unusable` and reads `credential_unusable` on its
   own card, or `listing` while its group is queued, and the group's other sign-ins
   read its list. If the group has only a refusal, a sign-in outside `unusable`
   reads `listing`. A failed or timed-out listing keeps the group's good list at the
   version it failed at, else the group's newest good list at another release, so
   one asked under a new release hides nothing. A failure with no CLI release of its
   own (such as a failed OAuth refresh) is stored at the release version another try of the
   group reported, else the claim's version (2026-11-19). It stamps that list with
   `checked_at`, `checked_version` and the refusals in force, so an older release's
   list brings back no refusal a newer listing cleared. With no good list, the sweep stores the group's first failure that
   is not a refusal, which its other sign-ins read. A failed listing is stored only
   while one of the sign-ins it tried is live, and a host without the CLI stores
   `listing_unsupported` only while one of the sign-ins its sweep found is live (all
   2026-11-18). The six-hour `RELIST_AFTER` read (2026-10-07) and #2184's retry of
   an `invalid_response` older than 30 seconds are gone: Refresh models now gives
   Settings a way to list a key the launcher refuses before any card exists. During
   the deploy, an API from before groups can still write a request that names a
   sign-in, not a group. The claim lists that sign-in's group, joining the group's
   waiting request, and drops a request whose sign-in row is gone. Until Deploy that
   API also finds no list under a sign-in, so its cards read `listing` and its
   launches are told to retry until its own worker lists each sign-in again, under the
   sign-in's id, which no group read uses. The migration keeps `requested`, so a
   request queued before it is claimed the same way; catalog reads count a pending
   pre-upgrade request keyed by `credential_id` as `listing` for its group without
   mutating `requested`, and the claim joins an expired or unleased pre-upgrade
   request into its group's waiting request (2026-11-19). Only this release writes a
   group's request, so the outgoing release reads one only while both releases run
   during the deploy; its read or claim then fails and rolls back, and nothing is
   lost (2026-11-18). The sweep leases requests (`FOR UPDATE
   SKIP LOCKED`, 10 minutes, at most two attempts, then `listing_timed_out`). A
   group's tries run one after another, so the sweep renews the lease before each
   try after the first (`renew_listing_lease`, 2026-11-18). A run that stores
   nothing, because a sign-in it used was replaced or revoked meanwhile, ends its
   lease at once. Its attempt still counts, as on main, so after a request's last
   attempt the next claim records `listing_timed_out` or keeps the group's good
   list instead of retrying. A replace queues its own request, so only a revoke
   during a request's last attempt leaves the group untried (2026-11-18).
   Renewing, ending and recording act only on the request the claim took, named by
   its `requested_at` and the claim's attempt count. A run past its lease whose
   request was claimed again or dropped therefore changes no request and stores
   nothing, so it cannot end or renew a newer claim's lease, drop an ask made
   meanwhile, or overwrite a newer claim's list (2026-11-18). Storing nothing loses
   the good list such a run took when the re-claim fails too. In both cases nothing
   lists the group again
   until the user presses Refresh models, adds or replaces a key of that kind, or
   a deploy bakes a newer CLI release. The
   enabled control worker drains durable requests at startup and reconnect in
   `GE_WORKER_CLI_MODEL_LISTING_CONCURRENCY` (2) independent lanes, each subscribing
   before its first read and claiming one request at a time, so one user's long group
   holds only its own lane. `claim_listings` leases one request per user, so one user
   cannot hold both lanes; two users' long groups can, and no cap is added (Code rule
   12; 2026-11-18). A SQL trigger on inserts, deletions and
   `requested` changes wakes `queue:cli-model-listing` on private
   `ge_worker_queues`. Empty queues have no timer; outstanding leases wake at their
   actual earliest expiry. A retryable provider failure sets its own claim's retry
   deadline, leaving the lane free to claim other users; failed queue operations back off from one second,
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
   with no list of its own reads the group's newest list, named by its release;
   Harbor installs the picked release in the trial container. A `models_api` row
   lists each group through its provider's HTTP catalog instead of a CLI: claude-code
   through Anthropic's models API, grok-build through the Grok chat proxy's
   `/v1/models`, including `context_windows`, and muse-code (since 2026-11-28) through
   Meta's `/muse-code/models`, with a sign-in's `providers.meta.api_key` as the bearer,
   each list stored at `*`. Five direct API-key rows (`openai`,
   `anthropic`, `google`, `deepseek`, `cheaperinference`) list under their catalog id
   at version `*`, retaining optional price, modality, parameter and provider fields.
   OpenRouter uses its shared `platform_catalogs` row, not a per-user row.
   cursor-cli's channel names a version and no linux
   digest, so its listing binary stays the digest-pinned package in
   `pinned_clis.toml` and its list is stored under `*`. A version outside the
   catalog is refused, never listed.
5. **With the user's own sign-in only.** Each run gets a fresh 0700 home holding
   only that credential. A due subscription token is refreshed first under the
   credential's refresh lock (ADR-0008). A sign-in that a refinement job's request is
   renewing (ADR-0092, decision 11) is not listed with, due or not: that try fails with
   `provider_unavailable`, as when a refresh meets an outage (2026-12-23). A rotated
   sign-in is read back through
   one `O_NOFOLLOW | O_NONBLOCK` `dir_fd`-walked descriptor (`pinned_clis.read_plain_bytes`,
   STA-246) before being written back to the vault. A refused refresh fails that sign-in's attempt with
   `credential_unusable` and cause `refresh_refused`, or `signin_missing` when the
   vault holds no secret for it. Since 2026-11-17 the worker logs one WARNING for
   each sign-in whose attempt failed, including one whose group kept its good list. The
   line names the harness, version, credential, reason, cause and exit status, and
   for a refresh, the error's own message (logged since 2026-10-23). It never holds
   token, vault or stderr text. A request whose two claims stored nothing, which
   `claim_listings` then records as `listing_timed_out`, logs no line. Revoking or
   replacing a sign-in takes it out of its groups' `unusable` and `asked`; revoking
   a group's last live sign-in drops the group's lists and requests. The sweep drops
   a group it found with no live sign-in only after checking that again under the
   group row's lock, so a sign-in added after its first check keeps its request. A refusal
   is stored only while its sign-in still holds the login (`fingerprint`) its try
   began with, so a key replaced during a sweep joins no `unusable` (2026-11-18). A replacement
   keeps the group's lists, so the sign-in reads and is admitted against them until
   the listing it queued is stored (2026-11-18, the orchestrator: the list belongs to
   the kind, and the queued relisting corrects it). When an ask already waits, the
   replaced sign-in joins it after the sign-ins asked before it, so its new secret
   goes untried, and a refusal of it unrecorded, if one of those lists (2026-11-18).
6. **The next CLI is a row.** `LISTING_ROWS` in `ge_core/cli_listing.py` names each
   harness's command, parser, sign-in file and whether it lists per release; a
   provider row's `effort_suffix_pattern` folds a CLI that lists one slug per tier
   into one base with those tiers (agy, 2026-10-02).

## Consequences

- A launcher card, or a first-time sign-in's pick, waits on `listing` (re-read when the
  main VM stores the listing, a `listings:` live event since 2026-11-03; a stall note after
  120 s); a dev stack without the consumer shows that state rather than running a CLI.
- A model a provider ships appears only after a listing one of these asks for: Refresh
  models, a new or replaced sign-in, or the start pass after a deploy bakes a newer
  CLI. Two sign-ins of one kind whose accounts see different models read one list
  for a shared CLI group, the one `listed_with` took; direct-provider API keys each
  read their own entry.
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
  only a subscription fetches a live one from the vendor. A CLI API proxy
  supplies its own listing on save or refresh (ADR-0040). Its Codex-format
  entries share the CLI parser for reasoning tiers and defaults.
- agy has a release row since Harbor `b881e89d` (PR #609), whose installer reads
  the picked version and checks its recorded digests.
- A build that cannot resolve a CLI's newest release with a linux build (a registry
  outage) fails rather than baking an older CLI; falling back to a committed pin is
  a structural choice left to the principal.
- `pinned_clis.toml` keeps only the linux rows Beast's classifier installs and each
  CLI's run fields (env, sign-in path, refusal), which the baked rows reuse.
