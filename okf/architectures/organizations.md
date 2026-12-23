---
type: architecture
title: "Billing organizations"
description: "Billing units (`organizations` and `organization_members`) that group compute spend across personal, shared, and internal accounts without colliding with task publishing `orgs`."
status: draft
tags: [architecture, billing, identity, organizations]
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/adrs/adr-0014-private-means-organization.md"
  - "okf/adrs/adr-0020-accounts-see-charges-not-cost.md"
  - "okf/adrs/adr-0043-organization-balance-and-grants.md"
  - "okf/adrs/adr-0046-prepaid-launch-gate.md"
  - "okf/architectures/task-orgs.md"
  - "okf/runbooks/workos-auth-foundation.md"
depends_on: []
covers:
  - "services/api/migrations/versions/20261203_organizations.py"
  - "services/api/migrations/versions/20261203_organizations_launch_cols.py"
  - "services/api/migrations/versions/20261207_last_launch_organization.py"
  - "services/api/migrations/versions/20261211_drop_last_launch_organization.py"
  - "services/api/migrations/versions/20261207_organization_invitations.py"
  - "services/api/migrations/versions/20261208_one_shared_organization.py"
  - "services/api/migrations/versions/20261212_ledger_compute_charge.py"
  - "services/api/migrations/versions/20261213_organization_billing.py"
  - "services/api/migrations/versions/20261213_launch_gate_attribution.py"
  - "services/api/migrations/versions/20261208_task_organization.py"
  - "services/api/migrations/versions/20261208_member_access_keys.py"
  - "services/api/migrations/versions/20261208_organization_runs.py"
  - "services/api/src/ge_api/routers/organizations.py"
  - "services/api/src/ge_api/services/launch_gate.py"
  - "services/api/src/ge_api/services/launch_organization.py"
  - "services/api/src/ge_api/services/organization_access.py"
  - "services/api/src/ge_api/services/organizations.py"
  - "services/api/tests/test_drop_last_launch_organization_migration.py"
  - "services/api/tests/test_additional_gradings.py"
  - "services/api/tests/test_launch_gate.py"
  - "services/api/tests/test_launch_gate_attribution_migration.py"
  - "services/api/tests/test_launch_organization.py"
  - "services/api/tests/test_member_access_keys_migration.py"
  - "services/api/tests/test_organization_access.py"
  - "services/api/tests/test_organization_balance.py"
  - "services/api/tests/test_organization_billing_migration.py"
  - "services/api/tests/test_organization_members.py"
  - "services/api/tests/test_organization_runs.py"
  - "services/api/tests/test_organizations_automatic_filing.py"
  - "services/api/tests/test_organizations_identity.py"
  - "services/api/tests/test_organizations_launch_cols.py"
  - "services/api/tests/test_task_organization.py"
  - "packages/ge-core/tests/test_organizations_metering_label.py"
  - "services/worker/tests/test_organizations_metering.py"
  - "services/zero/tests/billing-organizations.test.ts"
  - "web/src/app/(app)/settings/organizations.tsx"
  - "web/src/app/(app)/settings/organizations.test.tsx"
  - "web/src/app/(app)/settings/balance-card.tsx"
  - "web/src/data/billing-client.ts"
  - "web/src/data/billing-hooks.ts"
  - "web/src/data/billing-hooks.test.tsx"
  - "web/src/app/(app)/tasks/organization-work.tsx"
  - "web/src/app/(app)/tasks/organization-work.test.tsx"
  - "web/src/data/access-reset.tsx"
  - "web/src/data/access-reset.test.tsx"
  - "web/src/data/organizations-client.ts"
  - "web/src/data/organizations-hooks.ts"
  - "web/src/data/organizations-hooks.test.ts"
  - "services/api/src/ge_api/docs_seed/settings-billing-organizations.json"
sources:
  - resource: "packages/ge-core/src/ge_core/ports/identity.py"
  - resource: "services/api/src/ge_api/db/tables/identity.py"
  - resource: "services/api/src/ge_api/db/tables/run_groups.py"
  - resource: "services/api/src/ge_api/db/tables/jobs.py"
  - resource: "services/api/src/ge_api/db/tables/analyses.py"
  - resource: "services/api/src/ge_api/db/tables/compute_usage.py"
  - resource: "services/api/src/ge_api/db/tables/tasks.py"
  - resource: "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - resource: "services/api/src/ge_api/services/identity.py"
  - resource: "services/api/src/ge_api/services/workos_users.py"
---

# Billing organizations

Every account belongs to a billing **organization** (`organizations` and
`organization_members` in `services/api/src/ge_api/db/tables/identity.py`).
Billing organizations are separate from task-publishing **task orgs**
(`orgs` and `org_members`, `okf/architectures/task-orgs.md`): the two never
share a table, enum, Batch label, ledger prefix, or URL segment.

| Surface | Billing organization | Task org (`task-orgs.md`) |
| --- | --- | --- |
| Tables | `organizations`, `organization_members`, `organization_invitations` | `orgs`, `org_members` |
| Models | `Organization`, `OrganizationMember`, `OrganizationInvitation` | `Org`, `OrgMember` |
| Postgres enums | `organization_kind`, `organization_role` | none (`TEXT` check) |
| Key / FK column | `organization_id` (UUID) | `org` (slug) |
| GCP Batch label | `ge-organization` (step 2) | none |
| Ledger / lock prefix | `organization:<id>` (step 2) | `ge:org:<name>` (advisory lock) |
| URL segment | `/organizations` (step 3) | `/orgs` |

## Kinds and flat roles

`OrganizationKind` (`organization_kind`) holds three values:

- `personal`: single-user organization automatically created on first sign-in.
  A partial unique index (`uq_organizations_personal_owner`) guarantees at most
  one `personal` organization per `created_by` user, and a check constraint
  (`ck_organizations_personal_has_creator`) forbids a `NULL` `created_by`.
- `shared`: multi-user customer organization, made and managed through the
  `/organizations` routes (step 3, below). A person is in at most one
  ([ADR-0014](../adrs/adr-0014-private-means-organization.md)).
- `internal`: singleton platform organization (`Standard Environments`),
  enforced by `uq_organizations_internal_singleton`. `created_by` is nullable
  so the migration seeds it cleanly even on an empty `users` table.

`OrganizationRole` (`organization_role`) is flat: `owner` and `member` only.
There is no separate `billing` role (principal decision, 2026-12-03).

## Provisioning and backfill

- **Database trigger (`trg_users_personal_organization`):** `20261203_organizations.py`
  installs an `AFTER INSERT ON users` trigger (`ensure_personal_organization()`)
  before running its backfill. Every `INSERT INTO users` — including accounts
  created by the previous API revision during the migrate-to-deploy window as
  well as CLI/dev helpers — immediately receives its `Personal` (`personal`)
  organization and `owner` membership row in the same transaction via
  `ON CONFLICT DO NOTHING`.
- **First sign-in (`_create_identity`):** `services/api/src/ge_api/services/identity.py`
  also calls idempotent `ensure_personal_organization(session, user.user_id)`
  inside `resolve()`'s transaction (using `ON CONFLICT (created_by) WHERE kind = 'personal' DO NOTHING`
  and `ON CONFLICT (organization_id, user_id) DO NOTHING` so it composes cleanly
  with the trigger). A revoked session aborts before `User` insertion and
  creates no organization.
- **Migration backfill (`20261203_organizations.py`):** runs at deploy after
  installing the trigger, seeding the singleton `Standard Environments`
  (`internal`) organization, one `Personal` (`personal`) organization and
  `owner` membership per existing user, and `Standard Environments` memberships
  for every `admin` (`owner`) and `dev` (`member`) as of migration time. Later
  role changes do not sync `organization_members` in PR A; step 2's
  `launch_organization(user_id)` routes `admin`/`dev` launches directly by
  current `users.role`, and step 3's membership routes refuse to change the
  `internal` organization. All four backfill statements are idempotent
  (`WHERE NOT EXISTS` / `ON CONFLICT DO NOTHING`).

## Launch attribution and backfill (step 2, PR B)

Migration `20261203_organizations_launch_cols.py` (`d9f4a2b8c1e7`) adds nullable
`organization_id` to `run_groups`, `job_submissions`, and `analyses` (`UUID`,
`FOREIGN KEY` to `organizations.organization_id` `ON DELETE RESTRICT`, indexed)
and soft-referenced `organization_id` (`TEXT`, no FK, indexed with `started_at`
via `ix_compute_usage_attempts_org_started`) to `compute_usage_attempts`,
keeping `user_id` beside `organization_id` so multi-user organization invoices
can itemize by user name.

- **Single SQL resolution (`launch_organization(p_user_id text)` and `attempt_organization(p_subject_kind text, p_subject_id text, p_user_id text)`):**
  `launch_organization` returns `NULL` for platform launches (`p_user_id IS NULL`),
  the singleton `internal` organization (`Standard Environments`) for
  `users.role IN ('admin', 'dev')`, and otherwise the user's `shared` organization,
  or their `personal` one (`created_by = p_user_id`) when they are in none. The
  `shared` branch came with `20261208_one_shared_organization.py` (STA-598), which
  moved no existing row. `attempt_organization` first copies the
  saved `organization_id` from the parent `job_submissions` (`subject_kind = 'job'`),
  `analyses` (`'analysis'`), `task_qa_sessions` (`'task_qa_session'`) or `trace_groups`
  (`'trace_group'`) row when `subject_id` is a valid UUID, falling back to
  `launch_organization(p_user_id)` only when no saved launch organization applies (a
  row from before it was saved, or a deleted launch), so a post-submission role change
  never splits a launch and its attempts across different organizations. The last two
  kinds came with revision `200c049c7344` (STA-950), which adds a nullable
  `organization_id` (`FOREIGN KEY` `ON DELETE RESTRICT`, not indexed) to both tables;
  the [launch gate](#prepaid-launch-gate-sta-950) writes it, and nothing backfills it.
- **Fill-on-insert triggers:** `BEFORE INSERT` triggers on all four tables
  (`trg_run_groups_fill_organization`, `trg_job_submissions_fill_organization`,
  `trg_analyses_fill_organization`, `trg_compute_usage_attempts_fill_organization`)
  populate `NEW.organization_id` only when `NEW.organization_id IS NULL` and the
  launcher column (`submitted_by` / `user_id`) is non-null, covering every
  existing and future writer while preserving explicit `organization_id` values
  passed by a retry, a rerun or PR C.
- **Retries and reruns:** Agent retries, regrades and run-group retries copy
  their source job's organization when the new job has the same submitter and
  that person may still launch under it. The
  source organization qualifies if it is the submitter's current default, or
  if it is not internal and the submitter is a member. Internal membership
  alone is insufficient: the current role must make it the default. Run-group
  reruns, comparison reruns and campaign rejoins apply the same rule to the
  source group and pass it to both the new group and its child jobs. Otherwise
  `retry_organization` reads the new submitter's launch organization in the
  same statement (`coalesce(..., launch_organization(user))`), and the row
  stores it rather than leaving it to the insert trigger (STA-950).
- **Accepted follow-on work keeps its admitted organization (STA-950):** an
  oracle rung takes its nop's `organization_id`, the oracle's quality check
  takes the oracle's, and an automatic run-group retry the platform pays for
  takes the failed attempt's, even when the submitter has switched or left
  since. None of them is gated, so none may be filed somewhere not checked. A
  submitter's personal organization always qualifies, so a retry or rerun of a
  run from before they joined a shared one stays personal.
- **No launch names its organization:** nothing in a request, from a browser or an
  API key, picks it (STA-598 removed the choice STA-65 had added). A launch that
  sends `organization_id` gets a 422, as any unknown field does.
  `account_profile_rows.last_launch_organization_id`, which the choice wrote, was
  dropped by revision `d3e0b6d02a41` (STA-748); its downgrade adds it back empty.
- **Historical backfill:** updates all four tables in the same migration
  transaction, disabling and re-enabling `trg_compute_usage_attempts_append_only`
  inside that transaction (same pattern as `20260821_0000_108_draft_gate_subject.py`).
  `campaigns` carries no `organization_id` because campaigns have no launcher
  column and their runs live in `job_submissions`.

## Tasks and benchmarks (STA-598)

`tasks` and `custom_benchmarks` each have a nullable `organization_id`, added by
`20261208_task_organization.py` with a foreign key `ON DELETE RESTRICT`. It records the
organization a row was made in ([ADR-0014](../adrs/adr-0014-private-means-organization.md),
decision 6). Zero does not replicate the column; it compares the keys described under What
members can use.

Two `BEFORE INSERT` triggers fill it, so no writer sets it:

| Trigger | What a new row gets |
| --- | --- |
| `trg_custom_benchmarks_fill_organization` | `launch_organization(owner_id)` |
| `trg_tasks_fill_organization`, first version of an `org/name` | `launch_organization(contributor_id)` |
| `trg_tasks_fill_organization`, later version | What the version before it has, even if that is empty |
| `trg_tasks_fill_organization`, catalog task (`benchmark_reference`, not a fork) | Nothing; the trigger does not run |

`ge ingest` marks a task as catalog only after adding it, so the trigger does run there and a
brand-new task gets its admin's `internal`. A dataset publish marks it as it adds it.

A later version copies an empty value so that a private task from before its maker joined an
organization does not move into it at the next push.

## What members can use (STA-598)

For the members of a `shared` organization, its private tasks and benchmarks work as
published ones do for everyone. Members read and run them and may fork the tasks, but cannot
edit or delete them. A `personal` or `internal` organization opens nothing.

| Row | Opens to members while |
| --- | --- |
| Task | Its `organization_id` is their organization, and it is not a generated task awaiting security review |
| Benchmark | Its `organization_id` is their organization, and it is neither archived nor being deleted |

- **Each task goes by its own row.** A task someone made before joining stays theirs, even
  inside the organization's benchmark. Other members' task list, counts and Prompts for that
  benchmark leave it out, and so does a run they launch over the whole benchmark
  (`_select_custom_tasks`, `services/run_groups.py`). It is stored like a run of picked
  tasks, so it never passes for the whole benchmark. The owner, and anyone it is shared with,
  still gets a 409 over a task they cannot run. Completing a leaderboard round that lacks such
  a task gets a 409 that does not name it, unless the board counts any version and the
  benchmark holds a version they can open.
- **Runs have their own rule**, in the next section. A member's own run on a teammate's
  benchmark is also open to that benchmark's owner and the people it is shared with, as any
  run on it is.
- **Unsaved drafts stay hidden**, and only a task's author or an admin starts its gate or
  Harbor checks (anyone, on a benchmark reference task).

The rule is written twice, and the two must agree:

- **REST** reads the tables on each request: `member_task` (`services/task_access.py`) and
  `member_benchmark` (`services/benchmark_access.py`), both through `own_organizations`
  (`services/organization_access.py`).
- **Zero** compares stored keys. The task or benchmark holds `org_member:<organization id>`,
  and so does each member's account in `users.permissions` while it can sign in.
  Admin and dev accounts get the key for their own shared organization too.
  Personal and internal organizations give no member key.

`20261208_member_access_keys.py` puts triggers on `organization_members`, so joining or
leaving rewrites that account's keys in the same transaction. They also queue three things
for the worker: the fork facts that depend on what the account can read
([Zero display sync](zero-display-sync.md)), the leaderboards of its own benchmarks that
hold a task a teammate has a version of, and its run counts on tasks where a run was retried
or regraded on a teammate's version ([Analyze board](analyze-board.md)).

**Where members find it.** Evaluations (`/tasks`) splits My organization by category
(`organization-work.tsx`, sharing one `useSharedOrganization` lookup): teammates' private
benchmarks appear as a conditional My organization tab inside My benchmarks
(`benchmarks-pane.tsx`, `GET /custom-benchmarks?organization=true`), and teammates' private
tasks appear as a conditional My organization tab inside Tasks (`tasks-pane.tsx` +
`OrganizationTasksCard`, `GET /tasks?organization=true`, `/tasks?section=tasks&tab=organization`).
Only someone in a shared organization reads or sees either tab, and only once a teammate
has made something private in that category.

**Open pages update.** When an account's keys change, its tabs run their Zero queries
again. `AccessReset` (`web/src/data/access-reset.tsx`) asks REST again for each task,
benchmark and run on screen, and drops its cached answers for the rest. Archiving a benchmark changes no
account's keys, so its card stays in a section already open until that list is next read.
Nor does a teammate making a task or benchmark, so My organization shows the new one after a
reload, as My tasks does with one made in another tab.

## Runs members see (STA-598)

Members of a `shared` organization read each other's runs there. The rule is in
`services/api/src/ge_api/services/benchmark_access.py` (`organization_run`,
`organization_group`) and is the same on every lane.

| Row | Opens to members while |
| --- | --- |
| Run: its page, logs, trials, trial files and live transcript | It goes by their organization. Its task is that organization's or public, and is not a generated task awaiting security review. It is not owner-only or a draft's run. A regrade shows the work of the run it grades, so that run's task must be open too, and it must not be a draft's run |
| Run group | It is filed under their organization. It is not owner-only and runs no draft. Every task and run in it passes the row above. Its benchmark, if it has one, is public, or is the organization's and neither archived nor being deleted |

**Which organization a run goes by.** A group's run goes by the group's organization, and so
does a regrade whose grade replaces one of the group's. Any other run, an added judge's
included, goes by its own. This holds whoever starts the run and whoever pays:

- Someone who has left retries a group they launched here. The retry is billed to their
  personal organization, and members still see it with its scores.
- Someone retries a group they launched before joining. The retry stays private, even if the
  organization pays for it.

**What stays closed.** A member cannot cancel, retry or delete a teammate's run, open its raw
run folder or read a private analysis report. They can add a judge to a group, as anyone who
can read it can. Human review is read-only to them, and a round opens only to someone who can
open every run in it.

**Leaderboards and counts.** A member's leaderboard counts the groups they can open, and their
task run counts include the runs they can open.

**Stored keys.** REST checks the tables on each request. Zero shows a run, its trials or a
group that holds `org_member:<organization id>`, the key its members' accounts hold. A run
with private evidence never holds it. A group's key depends on who may read its tasks, so a
benchmark that is published, unpublished, archived or deleted asks for a rewrite of every
group with a run of its tasks, whether or not the run has a trial yet.

**Joining and leaving.** `20261208_organization_runs.py` widens the `organization_members`
triggers. They queue the run counts of each task the organization ran, and wake the account's
open transcripts, which check access again. A page open on a run loses it when the server
answers 404 (`RUN_ROOTS`, `web/src/lib/query-client.ts`).

**A purged run hides a dataset group's scores.** Every reader of the Run groups list gets one
stored row, and members cannot read a purged run. Once a run in a dataset group open to them
is purged, that row shows no scores to anyone, on every lane. The group's own page still shows
its submitter every value.

## Batch labels and metering accounts (step 2, PR C)

- **GCP Batch `ge-organization` label (`ORGANIZATION_LABEL`):**
  `BatchJobRequest.organization_id` carries the billing organization UUID beside
  `user_id`, validated by `_LABEL_VALUE` in `GoogleBatchClient._build` and
  written to both `job.labels` and `allocation_policy.labels` (invalid values
  are logged and omitted so Batch never refuses a job). Trial launches carry
  `organization_id` on `JobSpec` and `GcpBatchHandle` (no schema bump; pre-PR-C
  handles default to `None`), `gcpbatch`-lane plugin runs forward
  `analysis.organization_id` through `LaneJobs.run` / `BatchPluginJobs.run`, and
  GitHub review runners (`review_runners.py`) deliberately omit both `ge-user`
  and `ge-organization`.
- **Metering and ledger accounts (`organization:<id>`):** `Launch.organization_id`
  is written directly into `compute_usage_attempts` by `record_launch` from
  `JobUsageMeter._launched`, `cloud_run_recorder`, and `usage_backfill`
  (`backfill_jobs`, `backfill_analyses`; `task_qa` leaves `None` for the DB
  trigger). `account_for(payer, user_id, *, organization_id=None)` in
  `packages/ge-core/src/ge_core/metering/usage.py` posts `Payer.USER` estimates
  and allocations to `organization:<id>` when `organization_id` is present
  (falling back to `user:<id>` when absent), while non-user payers always stay
  on `platform:compute`. Because `compute_usage_amounts` is append-only,
  pre-PR-C rows retain `user:<id>` while post-deploy `billed`/`allocated` rows
  for the same attempt post to `organization:<id>`.
- **Charging enrollment (`charges_from`, STA-831):** `organizations.charges_from`
  (timestamptz) is NULL for every organization, and no route sets it yet. Once
  set, each close of an attempt the organization's member pays for, launched at
  or after it, posts a `compute_charge` ledger entry ([compute usage](compute-usage-metering.md#what-accounts-are-charged-sta-65),
  [ADR-0039](../adrs/adr-0039-compute-charges-post-to-ledger.md)). Triggers
  refuse an insert or change that sets it before the clock at that write
  (`clock_timestamp()`), so enrollment names a time ahead of the write; clearing
  it, or an update that leaves it unchanged, passes. Zero does not publish it, since the
  publication lists the other four columns by name.

## Plans, balances and starting grants (STA-920)

[ADR-0043](../adrs/adr-0043-organization-balance-and-grants.md) gives each organization one
`organization_billing` row (`organization_id`, `plan`, `balance_cents`), published to Zero
for live owner balance reads since `STA-951`:

| Column | Holds |
| --- | --- |
| `plan` | `prepaid` (`organization_billing_plan`); invoice plans come later as their own value |
| `balance_cents` | Credits less debits on `organization:<id>` in `ledger_entries`; work already running can take it below zero |

- **Provisioning.** `trg_organizations_billing` adds the row when an organization is inserted,
  whoever inserts it, and revision `4ae6095e95ee` added one for every organization then, with
  its balance summed from the ledger.
- **Only the ledger moves it.** `trg_ledger_entries_balance`, a constraint trigger deferred to
  commit, adds each entry's amount to the organization it credits and takes it from the one it
  debits. An entry naming an organization with no row fails its commit. A statement no trigger
  issued may not insert a balance other than 0 or change one (`refuse_balance_write`).
- **Starter grant.** `starter_grant` holds one amount (no row: no grant). Enrolling a
  `personal` organization, with `charges_from` going from NULL to a time, posts one
  `starter_grant` entry of that amount from `platform:grants`, unless it had one before.
  Shared organizations get none; joining, leaving and moving a boundary post nothing.
- **Pilots** get a `credit_grant` entry posted on purpose, as SQL ([ADR-0043](../adrs/adr-0043-organization-balance-and-grants.md) decision 4).
- **Reversals.** `uq_ledger_entries_reverses_entry_id` lets an entry be reversed once, and
  `trg_ledger_entries_reversal` refuses one that is not its mirror (same kind and amount,
  accounts swapped) or that reverses a reversal.
- **Who reads it.** `GET /organizations/{organization_id}/balance` (`routers/charges.py`,
  browser session) and Zero's `charges.balance` (`billingOwnedBy`: `kind IN ('personal', 'shared')`
  and `role = 'owner'`) answer an owner of a personal or shared organization with its plan and
  balance (`require_billing_owner`, `services/organizations.py`). A plain member and anyone
  asking about the internal organization get 403 over REST and no row over Zero; someone outside
  gets 404 over REST and no row over Zero. Settings → Charges (`balance-card.tsx`) reads Zero
  first with REST fallback (`billing-hooks.ts`, zero polling).

## Stripe Checkout (STA-937)

[ADR-0045](../adrs/adr-0045-stripe-prepaid-checkout.md) adds two owner-only browser
session calls for personal and shared organizations. Create a Checkout with
`POST /organizations/{organization_id}/billing/checkout` and `amount_usd_cents`
as an integer of at least 500. Follow the returned Stripe URL. A caller can
confirm payment using `POST /organizations/{organization_id}/billing/checkout/{session_id}/confirm`.
A plain member gets 403. Unknown organizations and Checkouts
outside the requested organization get 404. Checkout needs the Stripe API key
and a configured return origin. A payment with mismatched Stripe details gets 409.

In PR 3b (`STA-951`), Settings → Charges renders the **Balance** card (`balance-card.tsx`,
`data-docs-target="settings-charges-balance"`) targeting the viewer's owned `personal`
organization under My charges and the selected owned `shared` organization under Scope.
Owners choose `$25` / `$100` / `$500` presets or enter a whole-dollar USD amount of at least `$5`,
select **Add credit** to redirect to Stripe Checkout, and handle HTTP 503 inline when Stripe is
unconfigured. Returning with `?section=charges&org=<id>&checkout=success&session_id=<cs_...>`
or `&checkout=cancelled` validates `org` against the viewer's owned personal/shared organizations,
selects that shared scope when owned, fires at most one `confirm` call per `session_id` (ref-guarded,
zero polling), shows a distinct-colored status notice, and strips `org`, `checkout`, and `session_id`
via `router.replace`.

The signed `/api/stripe/webhook` relay applies Stripe payment, expiry, refund and
dispute events. An open Checkout can expire and a paid Checkout is credited once.
Each succeeded refund or dispute withdrawal debits the balance once. A failed or
canceled refund restores any posted debit once. A dispute inquiry moves no money and a
dispute win is handled manually. The Stripe payment records stay private to the API.

[Stripe usage delivery](../adrs/adr-0047-stripe-usage-meter-delivery.md) has its
own organization enrollment, `stripe_usage_from`. Billable organizations can
enroll from a future date. The worker sends the ledger cents for launches
covered by both charge and Stripe enrollment. Enrollment and the delivery log
stay outside Zero.

## Prepaid launch gate (STA-950)

Launches and downloads subject to [ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)
call `admit_launch` in `services/launch_admission.py`. The default policy
`require_prepaid_launch_balance` in `services/launch_gate.py` reads the payer organization's `charges_from`, plan and balance
in one statement (`organizations` left-joined to `organization_billing`, no lock), keyed by
the organization the caller names or else `launch_organization(user_id)`, and returns that
organization, or the named one when it finds none. Every caller stores the returned
organization on the row it writes, or passes it to the children of a fan-out, so a member
who switches organizations mid-request is billed to the organization that was checked. An
added judge maps each organization it read to the gate's answer (`checked_organizations` on
`retry_grading_job`); the operator retry gates the organizations its replacements stored,
which `retry_organization` resolved explicitly. Work that skips the gate keeps the
organization it was admitted under (see Retries and reruns above).
It refuses new work with `SpendRefused` when all three hold:

- `charges_from` is set and not after now (the organization is enrolled);
- its plan is `prepaid`;
- `balance_cents` less the organization's running work is 0 or less.

Running work is `in_flight_charges(organization_id=..., launched_from=charges_from)` from
[compute usage metering](compute-usage-metering.md): the charge so far of its open attempts
in `compute_usage_active` launched at or after `charges_from`, since the ledger debits no
earlier one. Only an enrolled prepaid organization makes that second read.

Anything else is allowed: no organization, no billing row, a later `charges_from`, any other
plan, or 1 cent left after running work. The refusal says the organization has no prepaid credit left and that an
owner must add some; it names no amount, because a plain member may not read the balance.

| Entry point | Where the gate runs | Answer |
| --- | --- | --- |
| `POST /jobs`, `ge ingest` | `submit_task_job` | 402 |
| Run groups, comparisons, campaign launch and join, reruns | once in `submit_group` / `submit_comparison`, before any child | 402 |
| Agent retry, grading retry | `retry_agent_job`, `retry_grading_job`, on the retry's organization | 402 |
| Operator run-group retry | once per (submitter, organization) of the replacements | 402 |
| Add a judge to a run group | once per organization the gradings are filed under | 402 |
| Automatic run-group retry the customer pays for | `_create_run_group_attempt_replacement` | `replacement_refused` |
| Validity gate, first rung | `enqueue_gate_run_idempotent` without a predecessor | 402 |
| Harbor checks | `enqueue_harbor_checks`, on the pick's owner | 402 |
| Trial analysis | `enqueue_trial_analysis` | 402 |
| Plugin runs: Analyze, refinements, triggers, Slack | `launch_plugin_run`, after its replay | `balance_exhausted`, 402 on the routes |
| Task QA and Benchmark Builder | creating a session, opening one, or a message to an idle or failed one | 402 |
| Trace upload | finalizing a trace group, on the folder owner | 402 |
| Refinement service jobs ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)) | `admit_job`, for each new job, before GitHub is asked and again after its answer, on the workflow's owner; the job row stores the organization | `balance_exhausted`, 402 |
| Paid downloads | once per authorized attachment GET, on the caller's launch organization | 402 |

Not gated, as work already accepted: an oracle rung chained behind its nop, the quality
check, Spot and placement replacements, an automatic retry the platform pays for
(`payer_for(FAILED, failure_reason)` of the failed attempt is `Payer.PLATFORM`, read before
a local regrade's retry switches to the agent run it clones), a message to a Task QA session
already queued, starting or running, and the conversion of a trace group already
finalized. A retry or rerun someone presses is gated whatever caused the failure, since it
is new work. `JobService.submit` in the worker has no production caller and is not gated.

A Task QA session stores the organization the gate returned each time its runtime starts;
a trace group stores it once, at finalize. The worker passes it to `cloud_run_recorder`.
On paid downloads, the response meter uses the organization the gate checked. An
authorized HEAD, text preview or direct GitHub redirect skips the download credit check.
An owner can add prepaid credit from Settings → Charges before the caller retries.
Since no organization is enrolled, nothing is refused yet.

## Members and invitations (step 3, STA-65)

`services/api/src/ge_api/routers/organizations.py` answers a browser session only;
an API key gets 403 (`deps.require_session`).

| Route | Who may call it | What it does |
| --- | --- | --- |
| `GET /organizations` | any account | Lists the caller's organizations, and the pending invitations sent to their stored email. An admin or dev also gets `internal`, whether or not they have a member row; nobody else gets it |
| `POST /organizations` | any account in no `shared` organization | Creates a `shared` organization the caller owns |
| `GET /organizations/{id}/members` | any member, but not of `internal` | Lists members by name, never email, and pending invitations with their email |
| `POST /organizations/{id}/invitations` | an owner | Invites an email as `owner` or `member` |
| `DELETE /organizations/{id}/invitations/{invitation_id}` | an owner | Withdraws an invitation |
| `POST /organizations/invitations/{invitation_id}/accept` | the invited account | Joins |
| `POST /organizations/invitations/{invitation_id}/decline` | the invited account | Deletes the invitation; nothing is joined |
| `PUT /organizations/{id}/members/{user_id}` | an owner | Changes a role |
| `DELETE /organizations/{id}/members/{user_id}` | an owner, or that member | Removes a member, or leaves |

Someone outside the organization gets 404, the same as for one that does not exist.
Anyone asking who is in `internal` gets 404 too, because a role change does not update
its member rows.
A 409 with the reason refuses:

- creating or accepting a second `shared` organization;
- every membership change to a `personal` or `internal` organization;
- an owner's change made by a plain member;
- an email that is already invited or already a member;
- a removal, a departure or a role change that would leave no owner who can sign in
  (`can_sign_in()`), except that an only member may leave.

An invitation to an address with no name, @ or domain is a 422 (`OrganizationInvitationCreate`,
by `EMAIL_SHAPE`, the rule a blog reviewer's address meets). Before STA-830 the 409 for an
email with no account also refused such an address from every owner but the platform owner.

**The last owner.** Each change to an organization first locks its `organizations`
row (`FOR NO KEY UPDATE`), then reads the caller's role and the owners. When two
owners remove each other at once, the second waits for the first to commit and is
judged on what is left. That lock does not block the foreign key check a launch makes.

**An only member may leave.** `remove_member` then deletes the organization's pending
invitations in the same transaction. The `organizations` row stays, because runs and bills
name it, and nobody can join it again. An owner whose other members cannot sign in is not an
only member, so they get the 409 until they remove those people.

Someone may be joining at that moment, and must not end up in an organization with no owner.
The lock on `organizations` does not stop them, since a join makes only a foreign key check
there. But a join deletes its invitation before it adds the member, so leaving locks the
invitations (`FOR UPDATE`) before it reads who else is a member:

- A join under way finishes first, and the owner is refused unless the newcomer is an owner.
- A join that comes second finds no invitation, and accepting gets 404.

**Locks around a membership.** Joining or leaving a shared organization rewrites the
account's `users` row, through the key trigger above, as the last step.

- Accepting an invitation and creating an organization lock that row first
  (`lock_joining_account`). Two joins that took it last could deadlock.
- Removing a member takes the board-key lock (`lock_board_keys`) before it deletes the
  membership, as ending a benchmark share does. A board key written from the old membership is
  then committed in time to be dropped with the account's other keys.

**One shared organization.** The trigger `trg_organization_members_one_shared` (function
`one_shared_organization()`) runs before each insert into `organization_members`. For a
`shared` organization it takes an advisory lock on the person, held until the transaction
ends, then raises `unique_violation` (23505) if they are already in another. When one person
joins two at once, the second waits for the first to commit and is refused. `_joining()` in
`services/organizations.py` turns that error into the 409. The request rolls back, so a
refused create leaves no organization and a refused accept leaves its invitation pending.
Sending an invitation to someone in another organization is not refused.

**Pending invitations** are rows of `organization_invitations`, one per organization
and lowercased email. `people_invitations` cannot hold them, because its sync deletes
accepted rows. Joining and withdrawing both delete the row, so only one of them can take it.

**An invitation expires 7 days after it is sent** (`ORGANIZATION_INVITATION_LIFETIME` in
`services/identity.py`), which is how long WorkOS's own last. From then on:

- Accepting or declining it answers 404.
- Neither the person invited nor the organization's members see it, over REST or Zero.
- An owner can invite that email again. `invite` deletes the expired row, which still holds
  the email's place in `uq_organization_invitations_email`, and adds a new one.

Nothing deletes an expired row before then, and no timer runs. A page opened before the
invitation expired shows it until the page is opened again; Accept there gets the 404.

**Nobody joins until they click Accept** ([ADR-0014](../adrs/adr-0014-private-means-organization.md)
decision 5, STA-830). A first sign-in joins nothing, whatever waits for its email.

**Accepting and declining need an email WorkOS has verified.** `email_verified` comes from
WorkOS's user record, read when the button is clicked, and anything but a literal `true`
counts as unverified. The invitation is matched to the email in that same record. Both
answer 403 when the email is unverified, 404 when the invitation is for another email, and
503 when WorkOS is down or sign-in is not WorkOS (local `dev_header`). An invitation that
has expired or is not to the account's stored email is a 404 before WorkOS is asked, and
the lookup holds no database connection. One that expires during the lookup is a 404 after
it.

- Accepting joins, and never changes a role the account already has.
- Declining (`decline_invitation`) deletes the invitation and joins nothing. The organization
  sees it gone, and an owner may invite that email again.

The invitations an account sees are matched to its stored `users.email`, which holds only a
verified email on new writes (STA-838). A row written before that keeps its email until the
next verified token or WorkOS refresh, so the verified-email check on Accept and Decline is
what joins or deletes.

**Any owner may invite any email.** The 201 is the same whether or not the email has an
account, so a successful invitation never reveals one. An email a member already holds is
a 409 "that person is already a member".

`check_invite` reads membership without a lock, before WorkOS is asked, so `invite` reads it
again after its insert, as a separate statement. Someone joins a shared organization only by
accepting an invitation keyed, like the new one, by email and organization. The insert meets
that open invitation (409 "that email is already invited"), waits for the accept claiming it,
or follows one already committed; the read then sees the join, and the 409 "that person is
already a member" rolls the insert back.

Accounts remain invite-only in Staging. Production open sign-up is planned in [ADR-0051](../adrs/adr-0051-open-self-signup.md).
When the platform owner invites someone to a shared organization they own, the route
requests a sign-up if no account that can sign in has that email and People has no
unexpired invitation for it. If WorkOS reports `user_already_exists`, the route skips
the People write and records the organization invitation as usual. For a refusal
without a code, only the exact message `User already exists.` has this effect.
Other refusals return 400. If sign-up is unavailable the route returns 503.
The platform owner can already see the app's accounts in People.
An invitation from any other owner sends no email. Once an
account holds that email, its owner sees the invitation, until it is accepted, declined
or withdrawn, or expires after 7 days.
Withdrawing the organization's invitation leaves any WorkOS invitation open. People can revoke it.

## Live reads (step 3, STA-65)

Zero publishes named columns of `organizations`, `organization_members` and
`organization_invitations`. Four queries give the same rows as the two REST reads above.
`usable` and `detail` are in `services/zero/src/queries.ts`, `invitations` and `received` in
`services/zero/src/queries-extensions.ts`:

| Query | Who gets rows | What it returns |
| --- | --- | --- |
| `billingOrganizations.usable` | any account | Their organizations, each with their own member row; `internal` for an admin or dev only |
| `billingOrganizations.detail` | a member, but not of `internal` | One organization and its members by name |
| `billingOrganizations.invitations` | a member, but not of `internal` | One organization's pending invitations with their email |
| `billingOrganizations.received` | the invited account | The pending invitations sent to their stored email, each with its organization and its sender's name (`inviter`, from `invited_by`) |

`internal` goes by the viewer's stored role. A demotion also changes their permission
list, so an open tab asks for a new token and Zero runs its queries again
(`okf/architectures/zero-display-sync.md`).

The page takes members from `detail` and pending invitations from `invitations`, and shows them once both answer. If
either cannot answer or is withdrawn, REST gives both. A tab opened before `invitations` shipped reads them from `detail`,
which no longer returns them, so it lists none until it is reloaded (STA-1061).

`invitations` and `received` leave out expired invitations by `ORGANIZATION_INVITATION_MS`, which
`services/zero/tests/billing-organizations.test.ts` checks against the API's lifetime.

For `received`, the query server reads the viewer's own `users.email`, which is in no
publication and only ever stores a verified email on new writes (`email_verified` literally `true` from the signed token or WorkOS user profile; pre-existing rows from invite-only accounts update on the next verified token or WorkOS refresh, with no backfill migration). The browser runs the same query with its session's email, so when the two
differ it shows no invitations.

## Settings › Organizations (step 3, STA-65)

The tab is section id `organizations` in `web/src/app/(app)/settings/settings-extensions.ts`,
open to every signed-in account (`audience: "all"`), at `settings?section=organizations`.
Settings → Task orgs (`task-orgs`, `okf/architectures/task-orgs.md`) is a separate tab, and
the old alias that sent `?section=organizations` there is gone.

The page (`organizations.tsx`) shows one card per organization, with its name, kind and
the viewer's role. An admin or dev may have no role in `internal`.

| Card | What shows |
| --- | --- |
| `shared` | Members with a role menu and Remove (owner only), Leave on the viewer's own row, pending invitations with their email and Withdraw (owner only), and an Invite by email field with a role menu (owner only) |
| `personal` | The name, kind and role. No member read is made |
| `internal` | The name and kind. No member read is made, because the list is a 404 for everyone |

A create form sits above the cards unless the viewer is in a shared organization; it waits
for the list to load, and shows if that read fails. An Invitations to you list, with who sent each
and Accept and Decline, appears when the viewer's stored email has any. The page offers only what the viewer's role
permits, and the API still decides each change: a refusal (409, 403, 503) shows its
`detail` in one red line, a message that several failed list reads and writes share shows once
there, a card's own failed members read shows on that card, and typed text stays in place. A create or invite still running keeps its disabled button and its own result when its field is edited or another action runs, and on success its field empties only if it still holds the text that was sent. Names, member names and emails wrap inside their card. The in-app guide is `settings-billing-organizations`
(its own slug, because `settings-organizations` is still the Task orgs guide), and its
target keys are `settings-organizations`, `-create`, `-invitations` and `-members`.

**Reads.** Zero answers first: `useBillingOrganizations` merges `billingOrganizations.usable`
(the viewer's role is their own member row) with `.received`, and each shared card's
`useBillingMembers` reads `.detail` for that organization. REST (`GET /organizations`,
`GET /organizations/{id}/members`) answers when no replica does, including through a
disconnect and re-sync. A write that the replica has not shown after `PENDING_WRITE_MS`
also triggers one REST read.

If Zero withdraws the detail while the card is open or on a return within the one-minute
TTL, `useZeroRevocationReset` cancels the old read and clears the saved members.
`useZeroRevocationGate` hides cached members until a fresh REST answer. A 401, 403 or
404 hides the replica's members too. When the detail returns for the same enabled card,
`useZeroRestQuery` rechecks that refusal once after reset, sharing any pending request.
Members stay hidden until REST succeeds.

The browser opens `usable` and `received` only when the identity carries an email.
Local `dev_header` sign-in has none, so there the list (organizations and invitations) reads
`GET /organizations`, and each card's members still read Zero.

**Writes** go to the `/organizations` routes. Each answer stays over the replica's rows
until the replica shows it (create, accept, decline, invite, withdraw, role change, remove or
leave), then the page refreshes the read once. A removal counts as shown only when a replica
row lacks the item, so while REST answers it stays gone until its one shot ends. When the shot
ends first, REST rereads and the answer stays on screen until that read returns; the
fallback then ends only when the replica shows the one value the write set (a role, or
whether a member, invitation or organization is listed) or that value changes to another, so
a change to anything else, a member's display name included, does not end it. An accepted
invitation counts as shown only when the organization is listed and the invitation is gone,
and a declined one when the invitation is gone.

Accepting and declining need an email WorkOS has verified, and local sign-in is
`dev_header`, so a local run reaches only their 503 refusal from
`/organizations/invitations/{id}/accept` and `/decline`.

## Rollout boundary

Launches are filed under the launcher's shared organization. Its members use its private tasks
and benchmarks and see each other's runs
([ADR-0014](../adrs/adr-0014-private-means-organization.md)).
Settings → Compute usage groups attempts by the organization stored on them, for the platform owner only
([compute usage](compute-usage-metering.md)). An organization's owners can read what it is charged
through the API and Zero, and plain members cannot
([charges](compute-usage-metering.md#what-accounts-are-charged-sta-65)). Settings → Charges shows each account its own charges across organizations, plus a shared organization scope for each of its current owners. The organization scope shows people and allows filtering their runs; on loss of ownership it returns to My charges. Per-user invoice line items are still to come.
