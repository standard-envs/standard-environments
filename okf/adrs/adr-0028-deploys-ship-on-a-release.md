---
type: adr
title: "ADR-0028: Production Deploys Ship on a GitHub Release or the Hourly Tick, Not on Every Merge"
description: "A merge to main builds its images only; an hourly scheduled Migrate run and a published GitHub release migrate and deploy, so production ships on a clock or on demand, never on a merge."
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
  - "scripts/dispatch_sandbox_bake.py"
  - ".github/workflows/build-images.yml"
  - ".github/workflows/release-healer.yml"
  - "infra/beast/arm-release-healer.sh"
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

# ADR-0028: Production Deploys Ship on a GitHub Release or the Hourly Tick, Not on Every Merge

## Status

Accepted. Supersedes decision 6 of [ADR-0011](adr-0011-main-vm-hosting.md)
("every merge builds, migrates and releases"); ADR-0011's other decisions stand.
Decision 8 (2026-12-11, STA-582) adds a four-hourly tick to the same scheme, and on 2026-12-14 the owner made it hourly.
Since 2026-12-23 a tick ships the newest built commit instead of refusing a tip still building.
Decision 9 (2026-12-22, REPO-SEPARATION PR 10) lets a private-repository merge wake Build.
Decision 11 (2026-12-24, STA-1553) puts Migrate and Deploy in one queue.

## Date

2026-12-10; decision 8 added 2026-12-11 and changed 2026-12-23; decision 9 added 2026-12-22;
decision 11 added 2026-12-24.

## Context

Since 2026-09-29 every owner merge to `main` ran CI, Build images, Migrate database and
Deploy. Merges land many times an hour, so production changed with each one: GitHub
recorded 51 `main-vm-release` Deployments on 2026-12-08 and 43 on 2026-12-09 (UTC days,
every state counted), and broken merges reached production one after another before
anyone could see what each changed. The owner decided that production moves only when he
chooses a batch.

On 2026-12-11 the cadence changed again (STA-582): choosing batches by hand held merged
PRs for hours or days, and the choice added nothing over shipping what `main` had built
and tested. The plan's recommended defaults were taken: a four-hour tick around the clock,
with Release now kept for an outage. On 2026-12-14 the owner moved the tick to every
hour: four hours had been chosen only to deploy less often, and an hour is the wait he wants.

Until 2026-12-23 a tick named `main`'s tip and nothing else, so it failed whenever the tip's
images were still building. The five ticks from 2026-12-22 01:37 to 2026-12-23 02:35 UTC all
failed that way while older commits sat built and unshipped.

## Decision

1. **A merge builds its images and stops.** CI and Build images run on every merge as
   before. Build pushes `sha-<commit>` images and the egress sidecar for the tip it admits;
   it skips a commit a newer merge superseded. Build compares the selected
   hosted SHA with the last successful production release. Until that SHA ships,
   even a docs-only merge builds again and can reuse unchanged images. A failed
   Migrate leaves that comparison unchanged. If the hosted marker has not
   succeeded, Build keeps the deployed hosted revision. Only when neither
   source is available does selection need verified Build history. A failure
   to read it then stops Build.
   Migrate database no longer follows Build images.
2. **A published GitHub release ships its tag's commit.** The orchestrator cuts one with
   `gh release create "r$(date -u +%Y%m%d-%H%M)" --target <sha> --generate-notes`, where
   `<sha>` is the full 40-character SHA of a `main` commit whose Build images `build`
   job succeeded, usually after 5 to 10 merged PRs, or sooner when a merged PR needs
   another live first. GitHub creates the new tag at that SHA. A tag that already existed keeps its own commit whatever
   `--target` says, so Release refuses a release whose `target_commitish` is not a full
   SHA (the event carries none for a branch) or differs from the tag's commit
   (`github.sha`); a failed Release starts no Migrate.
3. **The release goes through a `Release` workflow.** `release.yml` runs on
   `release: published` and names the tag's commit in its run title. Migrate database
   follows it by `workflow_run` and Deploy follows Migrate as before. Migrate cannot run
   on the release event itself: the migrator's GCP trust policy
   (`github_migrations.tf`) admits only `workflow_dispatch`, `workflow_run` and (since
   decision 8) `schedule` on `refs/heads/main`, and the `database-migration-dev`
   environment admits only the `main` branch, while a release run's ref is its tag.
   Through `workflow_run`, Migrate still runs on `main` with the owner's actor, so neither
   the environment nor the release path's role changes.
4. **Migrate refuses an off-main or unbuilt release up front** (owner's call, overruling
   the no-new-gates objection, as a preflight of the same kind as
   `require-migration-head.sh`). Right after naming the commit and checking out the
   workflow's own `main` commit on a hosted runner, before any self-hosted checkout,
   `pending` requires that `main` equals or descends from the commit (the compare API
   reads `ahead` or `identical`) and that a successful Build images run for it (looked
   up by commit, every page, and matched by title) has a `build` job that succeeded, or
   one that skipped while `deploy_decide.py pending`, given the arguments Deploy's own
   decision reads from `last-release.sh pending-args` (the last production release, and
   `--retry` after a failed attempt), finds nothing to build (an infra-only release,
   which Deploy's `terraform` and `gateway` jobs then ship). A `build` job skipped while
   images were needed, as a superseded run's is, or after a failed production attempt,
   when Deploy retries the release and the skipped run published no sidecar image, is
   refused. It runs for every release and tick,
   migration or not; a refusal fails Migrate, so Deploy never runs and nothing reaches
   beast, the database or the infrastructure. Without it a tag can name any commit,
   since Migrate's ref no longer says so, and a release could migrate ahead of its code
   or run an off-main commit's build on beast. A commit `main` has moved past still
   migrates when no newer migration landed; otherwise `require-migration-head.sh` refuses
   it. Migrate starts from the hourly tick, from a Release run fired by a published
   release (`workflow_run.event == 'release'`), or from a dispatch, replacing the
   narrowing `branches: [main]` gave.
5. **Deploy's `terraform` and `gateway` jobs need `build`** and run only when it succeeded
   or skipped (an infra-only release skips it), a second line behind the preflight: a
   failed build applies no infrastructure.
6. **The owner can dispatch a release or roll back.** `gh workflow run migrate-database.yml`
   decides and deploys `main`'s tip. A rollback uses
   `gh workflow run deploy.yml -f release=<run-id>-<attempt>` with the recorded
   Build ID for a pair. Legacy public records still take a full SHA. `DEPLOY_PAUSED` stops a tick's or a
   release's Migrate as it stopped a merge's; a dispatch still runs so Deploy records the
   pause and stops.
7. **Workflow completions set a one-shot deadline for the release healer.**
   On `main`, `.github/workflows/release-healer.yml` accepts a successful CI push by
   actor `130847618` or a Build images completion from this repository by that actor
   or the configured `vars.RELEASE_TRIGGER_ACTOR_ID`, excluding Build conclusions
   `success` and `skipped`. On beast, `infra/beast/arm-release-healer.sh` replaces
   pending `ge-release-healer-deadline-*.timer` units with a fresh `20m5s` deadline
   for `ge-release-healer.service` ([STA-1135](https://linear.app/standard-environments/issue/STA-1135)).
   The healer can rerun eligible CI or Build runs for the tip and dispatch a missing
   landing deploy. It acts on the CI or Build decision before reading landing's push paths
   from the tip it is comparing. Failed push CI and Migrate remain outside its scope.
   `DEPLOY_PAUSED` holds the landing dispatch, not CI or Build repair.
8. **An hourly tick ships `main`'s newest built commit** (recommended defaults taken 2026-12-11, hourly since
   2026-12-14, the newest built commit since 2026-12-23; STA-582 / run 12-10-26-mac-i).
   `migrate-database.yml` adds `schedule: [{cron: "23 * * * *"}]`: UTC, around the
   clock, off the hour because GitHub starts a cron late. A tick starts at `GITHUB_SHA`
   (`main`'s tip), walks back to the last production release's commit, and ships the first
   commit decision 4's preflight admits. That commit's Build images run has a `build` job
   that succeeded, or one that skipped while nothing the images carry changed since the
   last production ship. Commits still building ship with a later tick. When nothing newer
   is built the walk ends on the last release's own commit and the tick finds nothing to
   ship. With no release on record it judges the tip alone. A GitHub read that fails stops
   the tick instead of counting as unbuilt. The run's title was fixed at the tip before the
   walk, so Migrate uploads the chosen commit as the `tick-commit` artifact and Deploy
   reads it from the Migrate run it follows. A release still ships the one commit it names,
   and a dispatch `main`'s tip. A tick whose chosen commit already shipped finds no
   migration pending and nothing deployable; Deploy's `pending` job marks it a no-op when
   the gateway (against its own last apply) and Terraform decisions also find nothing, and
   jobs that open Deployments skip. The host image check can still run (decision 12). A failed
   attempt, or one a pause never made, runs its job. Migrate's and Deploy's `pending` jobs
   and the migrator's trust policy admit `schedule` with the same owner-actor test as every
   other event: a tick's actor is the account that last changed its cron line, so a tick
   ships only while the owner's merge made that change, and a line another account changed
   is skipped (PR #3892 review, 2026-12-12). Both jobs still obey `DEPLOY_PAUSED`, and a
   dispatch still runs through it so Deploy stays paused.
   Release now, for the principal and the orchestrators during an outage, is
   `gh workflow run migrate-database.yml`; a published release still ships one chosen
   commit at once, as decisions 2 and 3 say.
9. **A private merge wakes Build and nothing else** (REPO-SEPARATION PR 10, 2026-12-22).
   `build-images.yml` also runs on a `workflow_dispatch` with no inputs. Its `pending` job
   admits a dispatch on `main` by the owner or by the release-trigger App, whose actor id
   is the repository variable `RELEASE_TRIGGER_ACTOR_ID` (unset admits no App), and its
   `build` job also requires the `main` ref. The run is titled `Build images <sha>`, the
   title Migrate's preflight and the release healer match on, and it builds `main`'s tip:
   `build_admission` in `deploy_decide.py` refuses a head that is not the tip. Migrate
   and Deploy still admit the owner's actor alone and no trust policy changes, so the
   App's dispatch migrates and deploys nothing; what it built ships with the next tick,
   release or Release now, as decision 1 says of any merge.

   A dispatch has no triggering CI run. With `HOSTED_READER_APP_ID` set, Build
   requires the latest matching public CI push for that SHA to have succeeded
   before selecting the hosted revision. Without the reader, a dispatch skips
   the CI marker and checks the public diff. Migrate checks CI in its `migrate`
   job, so a release with no pending migration can ship a public dispatch build
   without that check.

   A dispatch uses the same comparison with production as a merge.
   Build's cancel-older lists `workflow_run` runs
   in `deploy_decide.py` and leaves dispatches alone. Admission refuses
   a dispatch whose tip has moved. A dispatched Build's `hosted-image-build`
   record is read like a CI-started run's in `hosted_build_record.py`.
   Dispatches that `pending` admits share one concurrency group, `build-images-dispatch`
   with `cancel-in-progress: false`, so a burst of private merges does not queue one Build
   each; every other run has a group of its own. This decision does not rely on queue
   order, and what GitHub does with the group was not observed. Deploy's `billing`,
   `gateway` and `terraform` jobs each keep one waiting run and replace it when another
   arrives. No change is lost, because each run decides on everything since the last
   applied run. Migrate and `apply` queue as decision 11 says.

10. **Migrate fixes the release ID before deciding whether to migrate.**
    With the hosted reader enabled, its pending job passes Deploy one
    `hosted-release` artifact, including on a run with no migration. It names
    an explicit public selection or carries the checked pair, Build run number,
    image digests and effective heads from the control-plane row. Deploy reads
    that Migrate run's selection even if another Build has since finished for
    the same public SHA. A skipped job leaves an earlier successful build
    of that SHA eligible. If only skipped jobs qualify, Migrate takes the
    pair unchanged from the last successful production release, or selects
    public scripts if that release has no pair. Gateway and Terraform still
    use the requested commit. A paired release reuses those digests directly and
    records them on the production Deployment for rollback. The database
    Deployment records the pair's effective heads when a migration runs.
    A rollback still requires a matching schema. See [ADR-0083](adr-0083-combined-hosted-release.md).

11. **Migrate and Deploy share one queue that keeps every waiting run** (recommended
    default taken 2026-12-24, STA-1553). Migrate's `migrate` job and Deploy's `apply` job both
    use the `production-deploy` group with `queue: max` and `cancel-in-progress: false`, so a
    migration waits for a running `apply`, and an `apply` waits for a running migration.
    They had separate groups because a group kept one waiting run, so a Deploy that joined
    Migrate's group cancelled the newer release's waiting Migrate (#532). GitHub added
    `queue: max`, which holds up to 100 waiting runs, on 2026-05-07.

    The separate groups let a migration land inside a running Deploy. On 2026-12-24 Deploy
    51575696709 checked the schema at 11:43:40 UTC, Migrate 51577623327 upgraded the database
    from 11:44:06, and Deploy then restarted the workers on the older code. They refused to
    poll from 11:49:50 to 12:05:55 while the VM reported healthy. Four of the 60 Migrate runs
    since 2026-12-22 09:03 UTC started while a Deploy was running.

    The shared group was tried first with two throwaway workflows (runs 51611325768 and
    51611325908): with `queue: max` both waiting jobs ran, one at a time, and without it the
    second arrival cancelled the first. GitHub does not promise the order, so an automatic,
    unpaused release that comes up after a newer release's migration skips itself, and that
    migration's own Deploy ships it. A rollback no longer replaces the release waiting ahead
    of it. An operator who cannot wait cancels the runs ahead of the rollback.

12. **Dispatch host image bakes separately** ([STA-1845](https://linear.app/standard-environments/issue/STA-1845)).
    Deploy's `sandbox-base` job runs on Ubuntu with the production environment and
    `deployment: false`. An uncancelled run needs a successful `pending` and successful
    or skipped `build` and `terraform`. An unpaused automatic run with a selection checks
    the pair if `apply` succeeded or skipped. An automatic dispatch failure leaves
    the app release intact. Manual rollback requires a successful `apply` and uses
    a separate queue to [invalidate pending work](../runbooks/main-vm.md#sandbox-host-image-bakes).

## Alternatives considered

- **Trigger Migrate database on `release` directly.** Rejected: its runs would have a
  `refs/tags/...` ref and the `release` event, which the migrator's trust policy and the
  migration environment's branch rule refuse, and changing both widens who can migrate.
- **A nightly or scheduled release.** First rejected as in ADR-0011 (the owner picks the
  batch, and a clock cannot tell when a PR needs another live first), then taken on
  2026-12-11 as STA-582's recommended default, a four-hour tick around the clock (hourly since 2026-12-14): a clock
  ships what is built and tested, and an outage still has Release now. It needs more than
  a `schedule:` line: Migrate's and Deploy's `pending` conditions and the migrator's trust
  policy must admit the event, as decision 8 does.
- **Let an unbuilt or off-main release fail in Deploy.** First chosen under the
  no-new-gates rule, then overruled by the owner: by the time Deploy's `build` fails,
  Migrate may have applied the migration and beast may have run the commit's build
  script, so decision 4 refuses it before either.
- **Run Build, Migrate and Deploy as one outer run of reusable workflows** (REPO-SEPARATION
  PR 10, dropped 2026-12-22). Rejected: the migrator's and deployer's trust policies require
  `workflow_ref` to be `migrate-database.yml` or `deploy.yml` on `main`
  (`github_migrations.tf`, `deployer.tf`), and what `workflow_ref` holds inside a reusable
  workflow was not tested, so an outer run may need a trust-policy change. The separate
  Migrate and Deploy queues it would also have replaced (#532) broke a release on 2026-12-24,
  and decision 11 joins them without an outer run.

## Consequences

- Production changes every hour, and at once when a release is published; merged
  PRs wait, built, at most one interval (a tick ships the newest built commit, so a PR built
  just after one waits until the next), and a migration waits with its code for the ship that
  carries it.
- The `migrate` job runs without an approval (`database-migration-dev` names no reviewer, GitHub
  API, 2026-12-24) whenever `pending` sets `migrate=true`: a migration changed since the last
  applied run, no applied run on record, or a newest migration run that did not succeed. Deploy
  waits behind that run. A tick that sets `migrate=false` never reaches the job.
- A release needs the owner's `gh` login, as the chain admits only actor `130847618`
  and a `workflow_run` carries the triggering actor; a release published by another
  account is skipped at Migrate's `pending` job.
- A tick runs as the account that last changed the cron line, which the owner-actor test
  in Migrate's and Deploy's `pending` jobs and the migrator's trust policy requires to be
  the owner; a cron line changed by another account stops every tick until the owner's own
  merge changes it again. The
  `infra/control-plane/dev` trust-policy change takes effect when a Deploy applies that
  root, so run Release now once after the merge that adds the tick: a tick that finds a
  migration pending before that fails at authentication, changes nothing, and the next
  tick (or that dispatch) ships it.
- A tick on a tip whose images are still building ships the newest commit behind it that
  is built, and its Migrate and Deploy titles still name the tip. If that commit needs a
  migration and `main` already holds a newer one, `require-migration-head.sh` refuses it,
  as it refuses a release, until the newer one is built. A tick with nothing to ship
  finds no migration pending and nothing deployable, and Deploy's `pending` job marks it a
  no-op when the gateway (against its own last apply) and Terraform decisions also find
  nothing. This opens no Deployment. A failed attempt, or one a pause never made, runs its job.
- Only a commit whose tree has `release.yml` can be released, so the first release names
  a commit at or after the one that added it.
- A release of an unbuilt or off-main commit is refused at Migrate's preflight and
  changes nothing; cut a release of a built `main` commit instead. An infra-only
  release needs no build: its skipped `build` job passes when nothing the images carry
  changed since the last production release. The preflight looks the Build images
  runs up by commit, so a built commit stays releasable however many builds follow it.
- A release whose tag already existed at another commit fails at Release and ships
  nothing; delete that tag or cut the release under a new one.
- A release of a commit that lacks a migration already on `main` is refused before
  Migrate opens its production Deployment, so it records no failed migration run and
  holds no later release or rollback. Release `main`'s newest built commit, or wait for a
  migration's Build.
- Releases published close together can cancel the newer one's waiting Deploy `apply`,
  `terraform` or `gateway` job, as merges could, leaving production without the newer one.
  The healer no longer retries it and nothing alerts: the orchestrator following each
  release is the only detector, and a new release of the newest built commit repairs it.
- Prereleases count: publishing one ships it like any other release.
- The landing site's `deploy-landing.yml` still deploys its separate Worker on merges that
  change `landing/` or a shared public-docs or consent input listed in the workflow's push paths.
- Beast runs the healer from the released commit, so the one live when this change
  merges still dispatches Migrate for `main`'s tip about 20 minutes after its chain
  stops. That deploys the merge carrying this change, and its `release.sh` links the new
  healer; set `DEPLOY_PAUSED=true` first to keep that merge for a release instead.
