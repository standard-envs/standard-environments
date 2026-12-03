---
type: architecture
title: "Billing organizations"
description: "Billing units (`organizations` and `organization_members`) that group compute spend across personal, shared, and internal accounts without colliding with task publishing `orgs`."
status: draft
tags: [architecture, billing, identity, organizations]
related:
  - "okf/architectures/compute-usage-metering.md"
  - "okf/architectures/task-orgs.md"
  - "okf/runbooks/workos-auth-foundation.md"
depends_on: []
covers:
  - "services/api/migrations/versions/20261203_organizations.py"
  - "services/api/tests/test_organizations_identity.py"
sources:
  - resource: "packages/ge-core/src/ge_core/ports/identity.py"
  - resource: "services/api/src/ge_api/db/tables/identity.py"
  - resource: "services/api/src/ge_api/services/identity.py"
---

# Billing organizations

Every account belongs to a billing **organization** (`organizations` and
`organization_members` in `services/api/src/ge_api/db/tables/identity.py`).
Billing organizations are separate from task-publishing **task orgs**
(`orgs` and `org_members`, `okf/architectures/task-orgs.md`): the two never
share a table, enum, Batch label, ledger prefix, or URL segment.

| Surface | Billing organization | Task org (`task-orgs.md`) |
| --- | --- | --- |
| Tables | `organizations`, `organization_members` | `orgs`, `org_members` |
| Models | `Organization`, `OrganizationMember` | `Org`, `OrgMember` |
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
- `shared`: multi-user customer organization (management UI/routes arrive in
  step 3).
- `internal`: singleton platform organization (`Standard Environments`),
  enforced by `uq_organizations_internal_singleton`. `created_by` is nullable
  so the migration seeds it cleanly even on an empty `users` table.

`OrganizationRole` (`organization_role`) is flat: `owner` and `member` only.
There is no separate `billing` role (principal decision, 2026-12-03).

## Provisioning and backfill

- **First sign-in:** `_create_identity` in `services/api/src/ge_api/services/identity.py`
  creates one `Organization(kind=PERSONAL, name="Personal", created_by=user.user_id)`
  and one `OrganizationMember(role=OWNER, user_id=user.user_id)` in the same
  `resolve()` transaction as the new `User`, `Identity`, and `Contributor` rows.
  A revoked session aborts before `User` insertion and creates no organization.
  (Local dev fixture helpers such as `testing.py` and `cli._ensure_user` are
  outside WorkOS sign-in and are not wired here.)
- **Migration backfill (`20261203_organizations.py`):** runs at deploy, seeding
  the singleton `Standard Environments` (`internal`) organization, one
  `Personal` (`personal`) organization and `owner` membership per existing user,
  and `Standard Environments` memberships for every `admin` (`owner`) and `dev`
  (`member`) as of migration time. Later role changes do not sync
  `organization_members` in PR A; step 2's `launch_organization(user_id)` routes
  `admin`/`dev` launches directly by current `users.role`, and step 3 adds
  membership management. All four backfill statements are idempotent
  (`WHERE NOT EXISTS` / `ON CONFLICT DO NOTHING`).

## Rollout boundary (steps 2–3)

This first step creates only the tables, enums, backfill, and first-sign-in
provisioning; no request body accepts `organization_id` (ID-01 holds).
Step 2 adds `organization_id` to launch tables and `compute_usage_attempts`
(retaining `user_id` beside `organization_id` so multi-user organization
invoices can itemize by user name), writes the `ge-organization` Batch label,
and posts ledger amounts to `organization:<id>`. Step 3 adds `/organizations`
management routes, the launch chooser, organization-visible runs in v1,
Settings → Compute usage grouping by organization, and disambiguation of the
existing `settings?section=organizations` tab for task orgs.
