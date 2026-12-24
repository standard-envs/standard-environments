---
type: adr
title: "ADR-0062: The public core and the private hosted platform"
description: "Which parts of Standard Environments stay in this Apache 2.0 repository and which move to a private hosted repository cloned into `.hosted/` that registers its own routes, activities, settings, queries and UI, with one extraction ticket owning each area."
tags:
  - adr
  - ownership
  - open-core
  - hosting
timestamp: "2026-12-17"
status: stable
related:
  - "okf/architectures/organizations.md"
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/runbooks/main-vm.md"
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/adrs/adr-0014-private-means-organization.md"
  - "okf/adrs/adr-0028-deploys-ship-on-a-release.md"
depends_on: []
links:
  - "https://linear.app/standard-environments/document/sta-1042-separate-the-apache-core-from-the-private-hosted-platform-1c745372dd6e"
  - "https://linear.app/standard-environments/issue/STA-1042"
  - "https://linear.app/standard-environments/issue/STA-1043"
---

# ADR-0062: The public core and the private hosted platform

## Status

Accepted on 2026-12-17. The decision was agreed in the
[STA-1042 plan document](https://linear.app/standard-environments/document/sta-1042-separate-the-apache-core-from-the-private-hosted-platform-1c745372dd6e)
(issue [STA-1042](https://linear.app/standard-environments/issue/STA-1042)). This ADR is
deliverable 01 of that plan,
[STA-1043](https://linear.app/standard-environments/issue/STA-1043).

The public starting point is `f8acdff728a9ac155f08b92dd25ce4cb58ea5470`, the tip of `main`
on 2026-12-17 at 05:07 UTC.

On 2026-12-22, [ADR-0083](adr-0083-combined-hosted-release.md) supersedes this ADR's
checkout layout, infrastructure ownership, release-transfer ownership and single
assembled migration head. The registration interfaces, public artifact rules and
separate Harbor pin below stand.

On 2026-12-22, [ADR-0086](adr-0086-refinement-service.md) allows one separate private
service with its own build, deploy and database, outside the composition, database and
release rules below.

## Context

This repository is public under Apache 2.0. It holds the evaluation engine and also the
hosted platform's commercial code: pricing, bill reconciliation, the ledger, prepaid
admission, Stripe, WorkOS sign-in, hosted signup, organization administration, and the
production infrastructure and release pipeline. Future commercial work needs a private
repository, and the hosted implementations need to leave the public tip without breaking the
running product or its data.

## Decision

1. **Ownership.**

   | Keep public | Keep private |
   | --- | --- |
   | Evaluation engine, task and benchmark formats, generic Harbor integration, CLI and SDK | The existing patched Harbor and RewardKit fork, private dependency credentials |
   | General UI, access checks, membership and ownership contracts, task publishing namespaces | Hosted attack surfaces: sign-up, authentication, invitations, account and organization administration |
   | Reusable GCP Batch execution, runner interfaces, resource measurements, production Terraform, IAM, capacity policy, managed runner publication and deployment | Code that reveals how we charge: commercial usage, metering, pricing, markup, cost classes and Stripe |
   | Generic launch and usage interfaces | Bill reconciliation, ledger, admission policy, commercial dashboards and future paid features |

2. **Split areas.** Where a public contract stays and its implementation moves, the
   interface and every public caller stay here, and the policy or provider moves.
   - The identity port, `IdentityProvider` in `packages/ge-core/src/ge_core/ports/identity.py`,
     stays public. The WorkOS implementation, its sessions, webhooks and account lifecycle
     move.
   - Usage recording stays public: the `RunnerLaunchMetering` port
     (`packages/ge-core/src/ge_core/ports/runner.py`), `LaneSpec.meters_compute`
     (`packages/ge-core/src/ge_core/lanes.py`), and the attempt, start, close and
     measurement records. Prices, markups, charges and ledger postings move.
   - Launches and paid downloads call `admit_launch` in
     `ge_api.services.launch_admission` (STA-1051). The policy receives the caller's
     session, user ID and optional organization ID. It returns the named payer or
     resolves one when omitted. A refusal raises `SpendRefused` without exposing
     a balance. It is a decision, may be asked more than once for one launch, and must
     not count or reserve. Resource access checks stay with the caller.
   - Fork creation calls `admit_fork` in `ge_api.services.fork_admission`. This is a
     separate policy because a launch call names no operation and a hosted fork rule
     may allow a billing-enabled user to fork without parent permission while
     refusing before copying. The policy receives the caller's session and user ID and returns the
     checked organization ID (or `None`), or raises `SpendRefused`; callers map the
     refusal to an amount-free 402. It is a decision hook and must be side-effect-free
     or idempotent per call. `create_app(fork_admission=)` and
     `cli.main(fork_admission=)` bind it per request or command, including the
     builder's inherited task context. With none bound the public build performs no
     lookup and adds no refusal.
   - Compute pricing, markup, payer decisions and close accounting call
     `ge_api.services.compute_accounting` (STA-1049). The policy receives the
     caller's session and supplies launch rates, current markup, a payer decision
     with its rule version, and the winning close's estimate and ledger/Stripe
     accounting. Attempts, starts, closes and measurements stay public. Since
     STA-1061 slice 1.6, with no policy bound a launch is recorded with no rates and
     a close with no estimate, charge or ledger entry; the close still names its
     payer. Public reconciliation and backfill stay outside this seam until
     STA-1061 removes them.
   - Transfer adapters count bytes and pass them to `record_transfer_event`
     (STA-1050). A deployment can supply a `TransferAccounting` writer from
     `ge_api.services.transfer_accounting`. It receives the caller's session,
     `TransferMeta`, byte count and event time. It owns pricing, the event
     insert and settlement in that transaction. With none bound the event is
     inserted unpriced.

3. **Composition.** The private hosted repository is a separate Git checkout in the
   gitignored `.hosted/` directory of a public checkout, with its own commit, branch,
   index, tests and push ([ADR-0083](adr-0083-combined-hosted-release.md)). Public
   development builds, tests and deploys with `.hosted/` absent. The public release
   pipeline selects one exact checked `main` commit from each repository, checks the
   private one out into `.hosted/` with a read-only GitHub App token, builds the
   combined pair and records both commits, check runs and image digests. Combined-release
   tests run in the pre-push hooks only, never in GitHub Actions. The combined build
   composes the existing API, worker, Next.js and Zero application at build and startup
   through explicit registrations for routes, activities, settings, queries and UI. Each
   private feature owns its behavior, tests, migrations and internal docs. A public
   interface is added only where a reusable contract is missing. There is no permanent
   source fork, no code downloaded at runtime and no new service, except the one
   [ADR-0086](adr-0086-refinement-service.md) allows.

   STA-1045 adds the public Python interfaces. The application calls
   `ge_api.main.create_app(settings, oidc_factory=...)`, attaches routers with
   `include_router` before the first OpenAPI read and passes its import target to
   `ge_api.serve.main(app=...)`. A router lifespan owns its services inside the API
   lifespan. On OIDC deployments the factory receives core settings, API settings
   and the session factory. Its async context supplies an `IdentityProvider` and
   closes before engine disposal. The API still checks durable keys first. Since
   STA-1061 slice 1.17 this repository has no provider for OIDC: without a factory the
   API and the worker refuse to start on an OIDC deployment
   (`build_identity_provider` in `packages/ge-core/src/ge_core/adapters/factory.py`).
   This repository has no WorkOS profile or invitation client since STA-1061 slice
   1.15, so a build that accepts invitations brings its own.
   Development keeps its header provider.

   Account storage fills missing names and emails from a profile source
   (STA-1061 slice 1.13): `ProfileSource`, `SignInProfile` and `ProfileUnavailable`
   in `ge_core.ports.identity`. A source names the one provider it serves and looks
   up one subject at a time. It answers None for another provider's subject, and
   raises `ProfileUnavailable` for a failed lookup when the caller asks for errors.
   `DatabasePrincipalRepository(sessions, profiles=...)` takes any source and fills
   nothing without one. This repository passes none since slice 1.15.

   `ge_worker.main.main(factory=..., oidc_factory=...)` accepts the same identity
   factory for job workers and a [worker registration](../runbooks/worker-loop.md#start-and-inspect)
   for the scopes the process serves. Omitting `factory` keeps the built-in
   registrations. `identity_startup` and `identity_recovery` on that registration
   run identity passes at the control worker's start and identity steps in the
   shared reconcile (STA-1056). `invitation_expiries` on that registration
   runs an invitation expiry consumer on the control queue (STA-1057), and
   `usage_delivery_consumers` and `usage_delivery_recovery` run a usage delivery
   drain and its reconcile wake there (STA-1053). Since STA-1061 slices 1.5, 1.12 and
   1.15 this repository supplies none of these, so one left unset runs nothing.
   STA-1044 owns the private repository and its
   release-pair record, and STA-1046 owns web and Zero composition.

   Pass the same `launch_admission=`, `compute_accounting=` and
   `transfer_accounting=` bindings to
   `ge_api.main.create_app`, `ge_worker.main.main` and `ge_api.cli.main`. Each ASGI
   scope, worker or command binds the policies for the duration of its work. Child
   tasks inherit them, including those that open a fresh session. Since STA-1061
   slice 1.6 each default is neutral and independent of the others: omitting
   `launch_admission` resolves the payer and refuses nothing (no
   [prepaid gate](adr-0046-prepaid-launch-gate.md)), omitting `compute_accounting`
   records use with no price or charge, and omitting `transfer_accounting` records
   bytes with no price or charge.

   `create_app(guide_folders=...)` adds a build's own in-app guides to the checked-in ones
   (STA-1062), so the guide for a page only that build registers lives beside the page.
   Each folder holds a `docs_seed.json` manifest and the guide files it lists. **Import initial
   guides** and **Update from repo** read the checked-in guides first and then each folder. A
   folder's guide replaces an earlier one with the same slug and takes the help keys it
   names from the others, so a guide can sit in both repositories while it moves. With no
   folder only the checked-in guides are read.

   Web and Zero build-time seams (STA-1046) keep core definitions in place and pair each
   surface with an extension module (`settings-extensions.ts`,
   `settings-surface-extensions.tsx`, `credentials-extensions.tsx`, `tasks-extensions.ts`,
   `tasks-surface-extensions.tsx`, `nav-extensions.ts`, `schema-extensions.ts`,
   `queries-extensions.ts`, `publication-extensions.ts`) and pure compose helpers
   (`composeSettingsSections`, `composeSectionBodies`, `composeCredentialPanels`,
   `composeTasksSections`, `verifyTasksSectionBodies`, `composeNav`, `buildProxyMatcher`,
   `composeSchema`, `defineValidatedQuery`, `composeQueries`, `publicationDocument` options,
   and an optional schema-bound `QueryRegistry` built via `createQueryRegistry(schema, buildExtra)` on `handleRequest`). `web/src/proxy.ts` keeps its Next.js static
   `config.matcher` literal pinned to `buildProxyMatcher()`, `web/src/lib/zero-reads.tsx`
   exports `useZeroDisplay`, `DisplayView`, `ZeroRowsOptions`, and `UUID_PATTERN`, and
   `services/zero/src/schema.ts` and `queries.ts` build one typed Zero schema, `zql`
   builder, `DefaultTypes`, query tree, and `publication.json` per build.
   Since STA-1061 slice 1.13 this repository's web has only the local development identity.
   A build that signs people in supplies the `/auth/*` pages and the WorkOS webhook relay and
   replaces the files that read a session: `web/src/proxy.ts`, `lib/auth-session.ts`,
   `lib/usage-viewer.ts`, `app/auth/actions.ts`, `app/api/ge/[...path]/route.ts` and
   `app/blog/draft-access/route.ts`. With OIDC configured and none of that supplied, this
   repository's versions name no user and never fall back to the development user.
   Navigation preserves core routes. Repeated extension links share one entry that
   requires every registered visibility predicate. Each extension query supplies a viewer
   policy that the query builder applies on every transform. Publication grants combine core and extension columns.
   `composeSettingsSections` throws on duplicate section IDs across core and extensions,
   `settings-surface.tsx` verifies 1:1 section/body parity at module load (and
   `SettingsSurface` renders only the verified module-level composition),
   `composeTasksSections` throws on duplicate Evaluations section IDs and
   `tasks-surface.tsx` calls `verifyTasksSectionBodies` at module load to enforce 1:1
   extension section/body parity,
   `createQueryRegistry` and `composeQueries` constrain their schema to extend `CoreSchema`
   (the schema core builds with no extensions, which a build's own `Schema` extends), and
   `composeQueries` throws on core `namespace.query` collisions; table/relationship
   uniqueness and core keyed-query parity are checked by tests. Those tests compare
   core lists with core lists (`CORE_NAV`, `CORE_SETTINGS_SECTIONS`, `CORE_TASKS_SECTIONS`, `CORE_KEYED_QUERIES`).
   Settings extensions may name a core tab in `before`. Tabs that name the same core tab
   keep registration order. Tabs without `before` follow the core tabs.
   Tests check the relative order of core tabs and the complete Settings order.
   Since STA-1569, a build that adds them registers Organizations and Usage
   before Task orgs, and People, Charges and Compute usage before Activity.
   Also since STA-1061, neither core nor the public `schema-extensions.ts` and
   `queries-extensions.ts` declare the People, compute usage, charge, organization billing
   and organization invitation tables and queries; a build that has those features supplies
   them. In `services/zero/tests`, `composition.test.ts` fails if the public modules declare
   any, and `handler.test.ts` lists every core query, so both fail in a build whose own
   modules declare some.

4. **One database, two migration chains.** Production keeps one database, and each
   repository owns one Alembic branch with one tip. Hosted revisions use `branch_labels`
   and `depends_on` for required public revisions, assembly keeps each chain's
   `down_revision` links, Migrate runs `alembic upgrade heads`, and the schema gate
   compares the database's revision set with the effective script heads. Production is
   never restamped, and customer data is never recreated: identifiers, memberships,
   historical prices, open attempts, balances and pending deliveries are kept as they are.

5. **Artifacts.** Commercial code stays out of plugin jobs, runner wheels, job images and
   every public artifact. Browser-delivered UI can be read by anyone who loads it, so all
   pricing and access decisions run on the server. Apache notices and the public CLI's
   publication stay as they are.

6. **Execution and Harbor.** GCP Batch execution in someone else's project stays available
   in the public source. Access to our paid infrastructure stays under hosted control. The
   patched Harbor and RewardKit fork stays private and pinned by commit, in
   `packages/ge-core/pyproject.toml` and `packages/ge-criteria/pyproject.toml`. It is not
   published or replaced with upstream, and this work does not make the public checkout
   installable on its own.

7. **No second product.** There is no community edition, no public database baseline and
   no history rewrite. Removing a file from the tip does not recall copies already
   released.

8. **Who owns each area.** Each area moves under one extraction ticket of STA-1042. The
   file-level inventory, with the public callers that must survive each move, is kept on
   STA-1043 in Linear, not in this repository.

   | Area | Destination | Ticket |
   | --- | --- | --- |
   | Private repository and its release-pair commit record (replaces `core.lock`) | private | STA-1044 |
   | Registration of API routes, worker activities and settings | public interface, private registrations | STA-1045 |
   | Registration of web routes, settings sections and Zero queries | public interface, private registrations | STA-1046 |
   | Hosted candidate builds from both revisions | private | STA-1047 |
   | Production migration chains | one tip per repository, effective heads compared to the database | STA-1048 |
   | Compute pricing and bill reconciliation | private; usage recording stays public | STA-1049 |
   | Transfer pricing | private; byte measurement stays public | STA-1050 |
   | Ledger, grants and prepaid admission policy | private; a public launch admission hook is added | STA-1051 |
   | Stripe Checkout, webhooks and reversals | private | STA-1052 |
   | Stripe meter delivery for compute and transfer | private | STA-1053 |
   | Usage, Charges, Compute usage and live billing views | private | STA-1054 |
   | Owner markup scheduling | private | STA-1055 |
   | WorkOS identity and sessions | private; the identity port stays public | STA-1056 |
   | Hosted signup, invitations and organization administration | private; membership and ownership contracts stay public | STA-1057 |
   | Production infrastructure and capacity policy | public | STA-1058 |
   | Job images and runner wheels | public, holding no private application code except the team-harness wheel, which a combined release's control plane adds to those every GCP Batch job installs ([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)) | STA-1059 |
   | Build, migration and deployment ownership | public; the private repository keeps only isolated candidate builds | STA-1060 |
   | Retired commercial code at the public tip | removed once its replacement is proven | STA-1061 |
   | Contributor docs and commercial operating details | split | STA-1062 |
   | Current public artifacts and hosted build outputs | audited | STA-1063 |
   | Rate change through the private owner dashboard | private, operational | STA-1064 |
   | A private feature shipped with no public change | proof | STA-1065 |
   | Evaluation engine, formats, Harbor integration, CLI, SDK, task publishing namespaces | public | stays |

## Consequences

- The public release pipeline here stays authoritative
  ([ADR-0028](adr-0028-deploys-ship-on-a-release.md) during the transition,
  [ADR-0083](adr-0083-combined-hosted-release.md) for the target design), and each
  repository's isolated candidate build keeps working until the combined release
  replaces its consumer.
- Each extraction ticket updates the ADRs, architecture notes and guides of what it moves,
  in the repository that owns that behavior after the move. This ADR changes no other
  note.
- Public PRs, logs and docs carry no sensitive values and no private implementation
  details. Several notes here still describe commercial operation in detail; STA-1062
  separates them.
- The public checkout keeps depending on the private Harbor fork through its commit pin,
  so building it still needs access to that fork.
