---
type: adr
title: "ADR-0083: One hosted release from two repositories"
description: "The public pipeline builds a pair of commits, deploys changed components and migrates one database from two Alembic branches."
tags: [adr, hosting, release, migrations]
timestamp: "2026-12-22"
status: stable
related:
  - "okf/adrs/adr-0028-deploys-ship-on-a-release.md"
supersedes:
  - "okf/adrs/adr-0062-public-core-private-hosted-boundary.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1237"
  - "https://linear.app/standard-environments/issue/STA-1042"
---

# ADR-0083: One hosted release from two repositories

## Status

Accepted on 2026-12-22 for [STA-1237](https://linear.app/standard-environments/issue/STA-1237),
revising the design for [STA-1042](https://linear.app/standard-environments/issue/STA-1042).
The public repository keeps the production pipeline. This supersedes the checkout
layout, infrastructure ownership, release transfer and single assembled head in
[ADR-0062](adr-0062-public-core-private-hosted-boundary.md). Its registration
interfaces, public artifact rules and separate Harbor pin stand.
[ADR-0086](adr-0086-refinement-service.md) exempts one separate private service, with
its own database, from this release.

This records the target design. [ADR-0028](adr-0028-deploys-ship-on-a-release.md)
describes the release path during the transition.

## Decision

1. Releases run one at a time — a newer run replaces a waiting one and loses no
   change because each run ships everything since the last applied one — and a
   public-only change never waits on the private repo.
2. Private changes take priority in the next release, and the pipeline skips both
   rebuild and deployment for a repository unchanged since the last released pair.
3. If a private update fails, production keeps shipping with the last good private
   SHA without a freeze, pause or drain.
4. Each implementation belongs in one repository, so the private repository holds
   no public code and private implementations leave the public tree only after a
   verified combined release.
5. Hosted attack surfaces (sign-up, authentication, invitations, account and
   organization administration) and code that reveals how we charge (usage,
   metering, pricing, markup, cost classes and Stripe) stay private, while
   infrastructure and deployments stay public, except the image build and deploy of
   the one service [ADR-0086](adr-0086-refinement-service.md) allows.

## Checkout and tests

Developers clone the private repository into the ignored `.hosted/` directory
of a public checkout. Each checkout has its own Git index, branch and push.
Public development works without `.hosted/`. The public core supplies the
registration interfaces, access checks and raw resource measurements.
Hosted features supply their own routes, workers, pages, settings, Zero
extensions and migrations through those interfaces.

The private pre-push hook tests affected features against the public checkout.
The public pre-push hook runs the affected public tests and, when `.hosted/`
is present, the private tests affected by the public diff. GitHub Actions
marks the commits and builds the combination without running tests.

## Release identity

Two releases can share a public commit and differ in their hosted features.
A private merge triggers the same public pipeline as a public release.
The trusted workflow selects the newest private `main` commit that passed its
checks. It checks out that SHA in `.hosted/` with a read-only GitHub App token.
Pull requests and forks receive no private checkout credentials.

A release ID identifies the selected pair. Its record holds both full SHAs,
their check runs and the image digests, replacing `core.lock` and the reverse
`.core/` checkout. Build, migration and deployment use that exact pair.

Migrate and Deploy wait in one queue that keeps every waiting run
([ADR-0028](adr-0028-deploys-ship-on-a-release.md), decision 11). A later arrival can name
an older commit, so an automatic release selects the current eligible revisions
when it starts and uses that pair throughout.

Compare each repository with its last released commit and rebuild images whose
inputs changed. A shared image can change while carrying the same private code.
Roll out changed components and reuse the other digests. For example, a private
web change leaves the public runner images and their deployments alone.

## One database, two migration chains

Each repository owns one Alembic branch with one tip. Label the hosted branch
with `branch_labels` and use `depends_on` for required public revisions.
Keep each chain's `down_revision` links intact during assembly. Run
`alembic upgrade heads` against the combined scripts without restamping the
database or rewriting applied history.

When a feature's code leaves the public tree, its applied public migrations and its
tables stay and only the Python table classes go. The public `env.py` lets autogenerate
compare only the tables a public class maps (`services/api/src/ge_api/db/unmapped_tables.py`),
so a generated revision never proposes dropping those tables or the ones the hosted chain
adds. Removing a public class therefore proposes no drop either: write that revision by hand.

Check each repository's branch tip separately. The schema gate compares the set
of revisions in `alembic_version` with the effective heads of the shipped scripts
after resolving dependencies. If the hosted tip depends on the current public
tip, Alembic records the hosted tip alone. Once the public branch advances
past that dependency, both tips appear. A row count cannot establish that the
database matches the release.
