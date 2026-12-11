---
type: adr
title: "ADR-0028: Production Deploys Ship on a GitHub Release, Not on Every Merge"
description: "A merge to main builds its images only; publishing a GitHub release migrates and deploys the release's commit, so the owner ships merged PRs in batches."
resource: ".github/workflows/release.yml"
tags:
  - adr
  - release
  - deploy
  - github-actions
timestamp: "2026-12-10"
status: stable
sources:
  - ".github/workflows/release.yml"
  - ".github/workflows/migrate-database.yml"
  - ".github/workflows/deploy.yml"
  - ".github/workflows/build-images.yml"
  - "scripts/release_healer.py"
  - "infra/main-vm/require-migration-head.sh"
  - "infra/control-plane/dev/github_migrations.tf"
related:
  - "okf/adrs/adr-0011-main-vm-hosting.md"
  - "okf/runbooks/main-vm.md"
  - "okf/runbooks/approved-database-migrations.md"
depends_on:
  - "okf/adrs/adr-0011-main-vm-hosting.md"
supersedes:
  - "okf/adrs/adr-0011-main-vm-hosting.md"
---

# ADR-0028: Production Deploys Ship on a GitHub Release, Not on Every Merge

## Status

Accepted. Supersedes decision 6 of [ADR-0011](adr-0011-main-vm-hosting.md)
("every merge builds, migrates and releases"); ADR-0011's other decisions stand.

## Date

2026-12-10.

## Context

Since 2026-09-29 every owner merge to `main` ran CI, Build images, Migrate database and
Deploy. Merges land many times an hour, so production changed with each one: GitHub
recorded 51 `main-vm-release` Deployments on 2026-12-08 and 43 on 2026-12-09 (UTC days,
every state counted), and broken merges reached production one after another before
anyone could see what each changed. The owner decided that production moves only when he
chooses a batch.

## Decision

1. **A merge builds its images and stops.** CI and Build images run on every merge as
   before. Build pushes `sha-<commit>` images and the egress sidecar for the tip it admits;
   it skips a commit a newer merge superseded, and its `build` job skips when nothing
   changed since the last release. Migrate database no longer follows Build images.
2. **A published GitHub release ships its tag's commit.** The orchestrator cuts one with
   `gh release create "r$(date -u +%Y%m%d-%H%M)" --target <main commit> --generate-notes`,
   naming a `main` commit whose Build images `build` job succeeded, usually after 5 to 10
   merged PRs, or sooner when a merged PR needs another live first.
3. **The release goes through a `Release` workflow.** `release.yml` runs on
   `release: published` and names the tag's commit in its run title. Migrate database
   follows it by `workflow_run` and Deploy follows Migrate as before. Migrate cannot run
   on the release event itself: the migrator's GCP trust policy
   (`github_migrations.tf`) admits only `workflow_dispatch` and `workflow_run` on
   `refs/heads/main`, and the `database-migration-dev` environment admits only the
   `main` branch, while a release run's ref is its tag. Through `workflow_run`, Migrate
   still runs on `main` with the owner's actor, so neither changes.
4. **No new check that the commit is on `main`.** Migrate's ref no longer says so, since a
   tag can name any commit, but such a commit fails in Deploy: Build runs only for `main`
   pushes, so Deploy finds no sidecar for it, and a migration on it is refused as not
   behind `main` (`require-migration-head.sh`). A commit `main` has moved past still
   migrates when no newer migration landed; otherwise it is refused and the release names
   a newer commit. Migrate starts only from a Release run fired by a published release
   (`workflow_run.event == 'release'`), replacing the narrowing `branches: [main]` gave.
5. **Nothing checks that the commit was built.** A release of a commit whose `build` job
   did not succeed fails in Deploy's `build` job, which cannot find that commit's egress
   sidecar. Deploy's `terraform` and `gateway` jobs now need `build` and run only when it
   succeeded or skipped, so that failure applies no infrastructure; this reorders jobs
   and adds no gate. Migrate may still have applied the commit's migrations first.
6. **Hand deploys and rollbacks are unchanged.** `gh workflow run migrate-database.yml`
   still decides and deploys `main`'s tip, and a rollback is still
   `gh workflow run deploy.yml -f release=<sha>`. `DEPLOY_PAUSED` stops a release's
   Migrate as it stopped a merge's.
7. **Beast's release healer repairs only CI and Build images.** It re-runs a lost or
   failed Build for `main`'s tip so a release can name it, and no longer dispatches
   Migrate when the tip is not live, which would deploy every merge 20 minutes late.
   `DEPLOY_PAUSED` no longer stops that repair, since CI and Build never read it.

## Alternatives considered

- **Trigger Migrate database on `release` directly.** Rejected: its runs would have a
  `refs/tags/...` ref and the `release` event, which the migrator's trust policy and the
  migration environment's branch rule refuse, and changing both widens who can migrate.
- **A nightly or scheduled release.** Rejected as in ADR-0011: the owner picks the batch,
  and a clock cannot tell when a PR needs another live first.
- **A gate that refuses a release of an unbuilt commit.** Rejected: no new gates; the
  release fails in Deploy and the owner cuts another.

## Consequences

- Production changes only when a release is published; merged PRs wait, built, until
  then. A migration waits with its code for the release that carries it.
- A release needs the owner's `gh` login, as the chain admits only actor `130847618`
  and a `workflow_run` carries the triggering actor; a release published by another
  account is skipped at Migrate's `pending` job.
- Only a commit whose tree has `release.yml` can be released, so the first release names
  a commit at or after the one that added it.
- A release of an unbuilt commit may apply its migration before Deploy fails at the
  sidecar lookup. Running containers keep the old code on the new schema, and any worker
  that restarts refuses to start (its schema gate needs the exact head) until a release
  of a built commit ships. Name a commit whose `build` job succeeded.
- A release of a commit that lacks a migration already on `main` is refused before
  Migrate opens its production Deployment, so it records no failed migration run and
  holds no later release or rollback. Release `main`'s newest built commit, or wait for a
  migration's Build.
- Releases published close together can cancel the newer one's waiting Deploy `apply`,
  `terraform` or `gateway` job, as merges could, leaving production without the newer one.
  The healer no longer retries it and nothing alerts: the orchestrator following each
  release is the only detector, and a new release of the newest built commit repairs it.
- Prereleases count: publishing one ships it like any other release.
- The landing site's `deploy-landing.yml` still deploys on merges that touch
  `landing/`, since it is a separate Worker this decision does not cover.
- Beast runs the healer from the released commit, so the one live when this change
  merges still dispatches Migrate for `main`'s tip about 20 minutes after its chain
  stops. That deploys the merge carrying this change, and its `release.sh` links the new
  healer; set `DEPLOY_PAUSED=true` first to keep that merge for a release instead.
