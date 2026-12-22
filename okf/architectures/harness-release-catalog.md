---
type: architecture
title: "Harness Release Catalog"
description: "Which harness CLIs accept a version pick, the synced table of their stable releases, and the operator command that refreshes it."
resource: "services/api/src/ge_api/services/harness_releases.py"
tags:
  - architecture
  - harbor
  - agent-harness
  - harness-versions
  - catalog
timestamp: "2026-10-12T02:40:00Z"
status: draft
sources:
  - resource: "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - resource: "packages/ge-core/src/ge_core/adapters/npm_releases.py"
  - resource: "services/api/src/ge_api/db/tables/harness_releases.py"
  - resource: "services/api/migrations/versions/20260923_harness_releases.py"
  - resource: "services/api/scripts/sync_harness_releases.py"
verified:
  by: "claude/in-app-plugins"
  at: "2026-10-12T02:40:00Z"
  method: "Read the two sentences against ReleaseArtifact.helpers/members, the npm and GitHub artifact builders, baked_clis and pinned_clis.install; test_pinned_clis, test_npm_releases and test_baked_clis red then green; the dev plugin-run image lists codex-code-mode-host beside codex. Earlier: Comment wording (2026-10-09): searched this note for the sign-in picture host comment in harness_releases.py; the only change drops a date from that comment, so no claim moves. The rest of the note was not re-read. Earlier: On-demand agent hosts (2026-10-08): read the paragraph against HARNESS_RELEASES in harness_releases.py and harness_hosts.py. The rest of the note was not re-read. Earlier: Attestation only (shared database clock, 2026-10-02): the sync now reads clock_timestamp() through ge_api.db.clock.database_now instead of a private copy; every catalog timestamp still comes from the database clock, as this note says; test_harness_releases_sync green."
  details: "Codex helper (2026-10-11): the artifact record names a row's helpers, and codex's row lists codex-code-mode-host, installed beside codex. Earlier: Attestation only (comment wording, 2026-10-09): harness_releases.py drops a date from one code comment; no host, row or behaviour changes. Earlier: On-demand agent hosts (2026-10-08): the host paragraph names the four rows with hosts and says they now add to derived hosts; the antigravity-cli row gains its updater, release bucket and sign-in hosts. Earlier: Earlier: agy release row (2026-10-02): rows table, the agy paragraph, digest admission, the artifact column, GitHub sync and runner re-admission; read against harness_releases.py (HARNESS_RELEASES, pin_kwargs, release_digests_value, admits_release_digests), adapters/github_releases.py, migration 2a7c4e1f9b3d, services/harness_releases.py and local_runner._admit_harness_version; test_harness_releases, test_github_releases, test_local_runner and test_harness_releases_sync red before, green after. Earlier: Harness release sync (2026-09-30): Refreshing it now says the worker's hourly harness-release-sync Schedule runs the same sync as the script, read against schedules.py and JobService.sync_harness_releases. Earlier: harness versions PR 499 CodeRabbit (2026-09-25): the freeze sentence now says a pickable harness with no pick and no live release runs unpinned, as freeze_harness_versions does; one clause added, re-read against services/harness_releases.py. Earlier: harness versions PR 499 (2026-09-25): added freeze_launch_versions, the one launch-level wrapper the CLI, jobs and run-group routes share; sentence added; test_harness_version_pins.py red then green. Earlier: harness versions PR 492 review 2 (2026-09-24): pinned_version now returns a pin only when the row admits it, so an npm tag or prerelease selector is never checked as a release pin; sentence updated; test_harness_releases red then green. Earlier: harness versions layer 3b (2026-09-24): new section 'Checking what a trial ran' for pinned_version, check_reported_version and VersionCheck in harness_releases.py, including codex's echo fallback read from the pinned Harbor source; test_harness_releases.py green. Earlier: harness versions layer 2 (2026-09-23): new sections on freezing a launch's versions (freeze_harness_versions) and runner re-admission (_admit_harness_version in local_runner.py). Read against services/harness_releases.py and adapters/local_runner.py; freeze, run-group, jobs and runner suites green. Earlier: harness versions PR 489 review 6 (2026-09-24): a fetch tied with the last applied one is stale (>=), and first_seen_at/withdrawn_at also come from the database clock (_database_now); sentence updated; sync tests red then green. Earlier: harness versions PR 489 review 4 (2026-09-24): a present non-string deprecated field now rejects the listing; sentence updated; npm test red then green (the superseded non-string-is-live test removed). Earlier: harness versions PR 489 review 3 (2026-09-24): fetch_npm_packument now has a 120-second total deadline (FETCH_DEADLINE_SECONDS) around the stream; sentence added; npm test red then green. Earlier: harness versions PR 489 review 2 (2026-09-24): fetch order uses the database clock (clock_timestamp), a listing with non-object metadata or a naive publish time is refused, an empty deprecated message counts as live, and the fetch checks the size cap before buffering a chunk. Three sentences updated; npm and sync tests red then green. Earlier: harness versions PR 489 review (2026-09-24): the sync refuses a listing with an admitted version lacking a publish time, serializes per harness with an advisory lock and skips a stale fetch (last_seen_at is now the fetch time), and the script disposes the engine inside run(). Refreshing it section updated; npm, sync and script tests red then green. Earlier: harness versions layer 1 (2026-09-23): written against the registry, npm adapter, table, migration 463a1b2c3d4e, sync service and script as committed; test_harness_releases.py, test_npm_releases.py and test_harness_releases_sync.py green on a fresh ge_test database."
  status: pass
stale_after: "2027-03-23"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/architectures/run-submission.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/harbor/harness_releases.py"
  - "packages/ge-core/src/ge_core/adapters/npm_releases.py"
  - "services/api/src/ge_api/services/harness_releases.py"
  - "services/api/src/ge_api/db/tables/harness_releases.py"
  - "services/api/migrations/versions/20260923_harness_releases.py"
  - "services/api/scripts/sync_harness_releases.py"
---

# Harness Release Catalog

Release rows carry no hosts (2026-10-19). A vendor CLI's reviewed setup and sign-in hosts
are a `REVIEWED_HOSTS` row in `reviewed_hosts.py` (plain data `harness_hosts` re-exports),
which needs no release feed: Claude Code,
Codex, Gemini CLI, Antigravity CLI, Grok Build, Cursor CLI and Muse Code have one; Muse Code has no
release row because Meta's installer is unpinned. Cursor's inference
host is `api2.cursor.sh`, measured from a signed-in `agent models` on 2026-11-16.
Antigravity's sign-in eligibility check reads `www.googleapis.com/oauth2/v2/userinfo`
before its first model call; every allowlisted RandomBench task failed on it with EOF on
2026-11-24, and the host joined agy's inference list on 2026-11-25. The row also names it in
`added_inference`, so a trial stored without it still compares as the same run
(`runner_route_hosts`). The proxy matches
hosts, not paths, so an allowlisted agy run can also reach the rest of that shared Google
API origin, Cloud Storage's JSON API included. Setup hosts add to what
`harness_hosts` derives, and inference hosts are opened beside the run's route; a vendor CLI
with neither a row nor an accepted provider is refused on an on-demand task. An explicitly
offline verifier retains its own network policy.

A harness CLI's version can be picked only when its pinned Harbor installer reads the requested version. `HARNESS_RELEASES` in `packages/ge-core/src/ge_core/harbor/harness_releases.py` holds one row per such harness: the Harbor kwarg carrying the version, the release source and package, the accepted version shape, whether the trajectory reports the CLI's own version, the release's linux build (`ReleaseArtifact`), and for an installer that verifies its own download, the kwarg carrying the release's digests (`digests_kwarg`). An npm row whose installer pipes the version to a vendor script in place of the package names that script (`install_script`): since the Harbor 0.28 pin (STA-378), claude-code installs every release through `https://downloads.claude.ai/claude-code-releases/bootstrap.sh`, which 0.25 used everywhere except Alpine, and its versions are still read from npm.

## Rows today

| Harness | Package | Self-reports version |
|---|---|---|
| `claude-code` | `@anthropic-ai/claude-code` | yes |
| `codex` | `@openai/codex` | yes |
| `gemini-cli` | `@google/gemini-cli` | no: its trajectory echoes `self.version()` |
| `antigravity-cli` | `google-antigravity/antigravity-cli` (GitHub) | no: its trajectory echoes `self.version()` |
| `grok-build` | `https://x.ai/cli/stable` (channel pointer) | no: its trajectory echoes `self.version()` |
| `cursor-cli` | `https://cursor.com/install` (channel pointer) | no: its trajectory echoes `self.version()` |

The `antigravity-cli` row (2026-10-02) needs Harbor `b881e89d` (harbor-patches #17), whose installer takes `version` plus `version_digests`, downloads that GitHub release's `agy_cli_<platform>.tar.gz`, checks it against the digest named for its platform, and runs with `AGY_CLI_DISABLE_AUTO_UPDATE=true` (harbor-patches#46, 2026-10-25; it sent `1` before). agy ignores `1` and honours only `true` (probed 2026-10-25 on 1.1.28, 1.3.5 and 1.4.5). With `1`, its background updater replaced the pinned binary with the latest release a few seconds after `agy models`, so a pinned trial ran a newer build, and one that started mid-swap died with exit 127. GE therefore supplies each harness's switch itself, on both lanes. The `[update_off]` table in `ge_core/pinned_clis.toml` names it per Harbor agent. `LocalHarborRunner._credential_channels` puts it in that agent's env, where it wins over any adapter's own value, and puts every switch in the verifier's env for CLI judges. `test_harness_releases.py` fails for a release row with no `[update_off]` entry, and `scripts/probe_cli_self_update.py` checks a candidate value; a run that exits non-zero (other than `timeout`'s 124) is reported as not tested, never as unchanged. The `grok-build` row (2026-10-19) reads xAI's channel pointer, a file naming only the current stable release (`ReleaseSource.CHANNEL`, `adapters/channel_releases.py`). The release is dated by the pointer's `Last-Modified`. Harbor's installer runs `install.sh -s <version>`, which downloads that release's binary with no digest check, so a pin is version-only, as for the npm rows. `aider` has no row because its `install()` never reads the version; a pick would be ignored while the trial still reported it. The `cursor-cli` row (2026-11-17) reads `https://cursor.com/install`, which embeds the current lab version (`2026.11.13-eacade1` that day) and publishes no `Last-Modified`, so the release is dated from the `YYYY.MM.DD` the version starts with. A later sighting on that same day is newer. A longer token, such as a `-preview` suffix, is not that version. A pin downloads `https://downloads.cursor.com/lab/<version>/<os>/<arch>/agent-cli-package.tar.gz` (Harbor `5f779de2`). The pointer names no digest, so the control-plane image keeps listing with the digest-pinned package. No self-update switch was measured, so `[update_off]` is empty. `test_harness_releases.py` re-derives every row's kwarg, package and self-report flag from the installed Harbor source, so a Harbor bump that changes any of them fails there.

Since `1924151c` (2026-11-05) Harbor fetches that release on the host and uploads the archive for the agent to unpack, because a task may fake `github.com` or freeze its clock; the row and its digests are unchanged.

The row names all four linux assets (2026-10-30), since agy publishes musl builds as well as glibc ones. A held digest never moves, and the sync adds any platform a recorded release lacks, so the first sync after a row gains an asset fills every release its source still lists. Harbor (harbor-patches #64) installs a platform with no recorded digest unchecked and prints `no recorded digest for <platform>`, because a group retry copies its source job's `version_digests` and cannot gain one; a fresh launch reads the release's stored artifact. A recorded digest that does not match still refuses.

## Admission

`bare_version` (2026-11-13) is the one place a CLI's captured `--version` output becomes a version, for every harness, row or not: an already bare value stays, else the version on the last line, else `unknown`; a `v` printed before the version is dropped either way, since no row, pin or catalog entry carries one; a version longer than `MAX_VERSION_CHARS` is `unknown`, since no pick could carry it. Ingest calls it, so a row's shape check below never sees warning text; round replay pins a stored version only when it is already bare.

Installers splice the version into shell unquoted, so `HarnessRelease.admits()` requires both the row's anchored shape and the character set `[A-Za-z0-9._+-]`. A row whose shape is unanchored, fails to compile, or matches a shell probe such as `1.2.3;id` is refused at construction. The digests value is spliced too, so `admits_release_digests` accepts only `<platform>=sha256:<64 hex>` entries, once each, for the row's own platforms.

## The catalog table

`harness_releases` (migration `463a1b2c3d4e`) is keyed by `(harness, version)` and stores `published_at`, `source`, `first_seen_at`, `last_seen_at`, `withdrawn_at` and, since migration `2a7c4e1f9b3d`, `artifact`: the release's linux build as its source lists it (url, digest, archive member, `helpers` when the row names any, and, for GitHub rows, `platform_digests`), or null when it has none. The sync upserts and never deletes. A release that is deprecated in the registry (a non-empty `deprecated` message; npm writes an empty one to undeprecate), or missing from a later registry body, gets `withdrawn_at` set once, except on a channel pointer: it names only the newest release, so every release it has named stays live (`ReleaseSource.lists_every_release`, 2026-10-19). Grok's picker therefore grows from 1.0.62, the stable release on the first sync, and earlier releases are not offered; a release that becomes live again has it cleared. A row's `helpers` are other members of the same archive the binary needs beside it: codex 0.162 runs its shell tool through `codex-code-mode-host`, so the control-plane image installs that next to `codex` (2026-10-11). Read helpers return the newest live releases, the newest live release, whether a version was ever cataloged (withdrawn or not), and the last successful sync time.

## Refreshing it

The control worker refreshes each harness at startup, retrying only failed feeds; an admin can refresh one card's harness, and an admitted unknown exact pick refreshes that harness once. `services/api/scripts/sync_harness_releases.py` runs it once by hand. A sync reads npm rows from `registry.npmjs.org` and GitHub rows from `api.github.com` (`adapters/github_releases.py`: published, non-prerelease releases, at most 20 pages of 100 and 8 MB a page, each linux asset's sha256 recorded; a release published before its linux build is uploaded is skipped until a later sync finds it), keeping only versions the row admits, which drops alpha, nightly, preview and per-platform builds. Each npm packument is capped at 64 MiB and each GitHub page at 8 MB, and each registry fetch has a 120-second deadline for the whole download, since HTTPX's own timeout is per read (`npm_releases.py`, `github_releases.py`). The request releases its catalog-read connection before refreshing; the sync reads the database clock in a short session, downloads with no session open, then writes in a new transaction. Concurrent refreshes of the same harness and database in one process share the running task, including admin and on-miss requests; one canceled waiter does not cancel it. The task is discarded when it finishes, so a later unknown pick can refresh again. On shutdown the API and worker cancel and await any shared sync before disposing the database engine. When an unknown pick needs a refresh and its feed fails, the API answers 503 with the harness name; a known pick needs no refresh, and the admin Refresh retains its 502 response. An empty or failed listing, or one where an admitted version has non-object metadata, a non-string `deprecated` field, or no timezone-aware publish time, leaves that harness's rows untouched, and the script exits non-zero naming it. Syncs across processes take a per-harness advisory lock for the write, `last_seen_at` records when the applied body was fetched by the database clock, and a sync whose fetch began at or before the last applied one changes nothing; every catalog timestamp comes from the database clock. Uncataloged admitted picks are checked before the request commits once; distinct missing harnesses refresh concurrently before the picks are checked again. Launches refresh picks only for their target harnesses, or their agents when there are no targets; a pick for another harness is still refused. A changed live release list emits `platform_models` in the same transaction, and the admin card rereads itself even when its list did not change.

An image build resolves its baked CLIs from the same listings, so Build images and Deploy pass the job's token to `build_hosted_image.py` as `GE_RELEASES_TOKEN`, and `fetch_github_releases` sends it to GitHub. The lookup never reads `GH_TOKEN`, which belongs to `gh` and to the git logins `gh` hands out on beast. An anonymous lookup shares 60 calls an hour per address, and a build fails on the one that finds them spent. The worker and on-demand syncs carry no token and stay anonymous.

## Freezing a launch

The roster reads the live release version strings for suggestions. Launch admission reads the pinned release's installer data when it needs it.

The shared Version field suggests every live release from the roster, newest first. An exact version typed on a benchmark or campaign launch card uses the same catalog and version-shape check as a suggestion. The card shows the refusal for an unknown release. Campaign joins keep the host's pin. Clearing a version restores the newest release the card shows.

The roster checks exact versions before reading model choices for pickable harnesses while version picking is enabled. A recorded, withdrawn release still passes this check. The version switch and each installer's release row determine which harnesses get this early check.

`freeze_harness_versions` turns a launch's picks into the releases it runs: a pick must pass `admits()` and exist in the catalog (withdrawn rows included, so retries of old launches still validate); a pickable harness without a pick takes the newest live release, and runs unpinned when it has none; a harness with no row may not be picked. Nothing is frozen, and any pick is refused, while `GE_HARNESS_VERSIONS_ENABLED` is off. [Run submission](run-submission.md) covers where the frozen map goes. `freeze_launch_versions` wraps it for a whole launch (its targets or a team lineup's catalog seats, else its agents) and re-raises a refusal as the caller's own error; the CLI, `/jobs` and run-group routes all go through it, and the comparison route resolves a harness left on newest once for every sibling.

## Runner re-admission

`LocalHarborRunner` re-admits every `agents[]` kwarg against the pinned agent's declared launch options, and `version` is not one of them. `_admit_harness_version` takes the release row's kwarg out first, refuses a value `admits()` rejects, refuses any `version` on a harness with no row, and puts the admitted value back after the launch-option check. For a row with `digests_kwarg` it does the same with the digests: a digests value without a version, or one `admits_release_digests` rejects, is refused.

## Checking what a trial ran

`pinned_version` reads a trial's pin from `config.agent.kwargs` under the row's kwarg, and only a value the row admits counts (an npm tag such as `latest` is not a pin), and `check_reported_version` compares it with the trajectory's own `agent.version`: `match`, `mismatch`, or `unverified` when the row does not self-report or the report fails `admits()`. An unpinned trial, or a harness with no row, gets no check. Harbor's codex converter falls back to the requested version when a rollout carries no `cli_version`, so a codex `match` can be that echo, while a codex `mismatch` is always a real difference.
