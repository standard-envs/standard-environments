---
type: architecture
title: "Task orgs: who may publish under an `org/name`"
description: "Orgs own the `org` of task identities: explicit task orgs are created in Settings or `POST /orgs`, bare uploads claim only the uploader's own user-id org, owners add members by email or link a GitHub Organization, and one guard refuses versions that would take over another author's task."
status: draft
tags: [authoring, identity, security, repo-sources]
sources:
  - resource: "services/api/src/ge_api/services/orgs.py"
  - resource: "services/api/src/ge_api/services/bundles.py"
  - resource: "services/api/src/ge_api/services/review.py"
  - resource: "services/api/src/ge_api/services/authoring.py"
  - resource: "services/api/src/ge_api/routers/orgs.py"
verified:
  - by: "claude/test-session-autoflush"
    at: "2026-10-12T01:33:52Z"
    details: "Dependency only (test session autoflush, 2026-10-12): test_task_orgs.py gained one flush after the test's own edit in test_an_org_holding_other_authors_tasks_is_not_claimable; the test asserts the same refusal. No sentence here is changed."
    method: "Dependency-only: Read the test's diff and this note's rules on claiming an org (the claim bullets); the rest of the note was not re-read."
    status: unknown
  - by: "claude/upload-sessions"
    at: "2026-10-11T21:45:15Z"
    details: "Upload sessions review (2026-10-11): the index_prepared_bundle caller row names the upload session finalize beside POST /bundles."
    method: "Read against services/upload_sessions._finalize, which calls index_prepared_bundle under routers/bundles.ingest_refusals. The rest of the note was not re-read."
    status: pass
  - by: "claude/rewardkit-criterion-names"
    at: "2026-10-11T23:50:00Z"
    details: "Attestation only (rewardkit rubric layouts, 2026-10-11): authoring.py gains is_rubric_toml_path and the editor's RewardKit write policy now allows one TOML per dimension folder under tests/ or a rubric folder; searched this body for toml, rubric, criteria and editor, and it names none, so nothing it describes changed."
    method: "authoring.py gains is_rubric_toml_path and the editor's RewardKit write policy now allows one TOML per dimension folder under tests/ or a rubric folder; searched this body for toml, rubric, criteria and editor, and it names none, so nothing it describes changed."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:24:40Z"
    details: "Credential check (2026-10-11): draft file writes run the upload credential check. The rest of the note was not re-read."
    method: "Read the added sentence against authoring.write_draft_file (check_written_files); test_a_written_file_holding_a_credential_is_refused."
  - by: "claude/benchmark-prompts-workspace"
    at: "2026-10-11T18:00:00Z"
    method: "Attestation only: services/authoring.py adds read_bundle_text, which reads one file of a stored bundle as UTF-8 for the prompt workspace and writes nothing, so no org rule here changes; searched the body for authoring writes and the draft save path."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-11T00:00:00Z"
    method: "Written with the code. Each rule below has a test in test_task_orgs.py or test_orgs_api.py that failed before the guard was wired and passes after; the import refusal is covered in test_repo_imports_api.py."
    status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/repo-sources.md"
depends_on:
  - "okf/architectures/repo-sources.md"
covers:
  - "services/api/src/ge_api/services/orgs.py"
  - "services/api/src/ge_api/routers/orgs.py"
  - "services/api/src/ge_api/db/tables/orgs.py"
  - "services/api/migrations/versions/20261010_orgs.py"
  - "web/src/app/(app)/settings/task-orgs.tsx"
  - "web/src/app/(app)/settings/task-orgs.test.tsx"
  - "web/src/data/orgs-client.ts"
  - "web/src/data/orgs-hooks.ts"
---

A task's identity is `org/name`, and `org` is the group whose members may publish under it. Org names are global, like task identities: two users cannot each have their own `acme`.

> **Task org vs billing organization:** Task orgs (`orgs`, `org_members`, `/orgs`) govern only who may publish under a task's `org/name` namespace. Billing **organizations** (`organizations`, `organization_members`, `okf/architectures/organizations.md`) are a separate concept that groups compute spend and memberships across `personal`, `shared`, and `internal` units; the two never share a table, enum, Batch label, ledger prefix, or URL segment.

For an authenticated upload, a bare `[task].name` uses the pusher's user ID as
its task org. A GitHub import uses the repository source owner's user ID.
The stored declaration and digest use the qualified name. A qualified name
continues directly to the same publication rules.

## Who may add a version

`org_refusal` in `services/orgs.py` is the one guard. It returns why a write is refused, or nothing, and each caller raises its own existing error. `org_refusals` gives the same answers for a list of names, in list order. It reads each fact once for the whole list, in one statement for which unversioned names' orgs exist and one for which orgs hold the user (`member_orgs`, which `is_member` also asks) however many orgs the list spans, and it decides nothing after the first refusal, so a name later in the list never claims an org. With `claim=False`, it checks without locking or creating the caller's own org:

| Caller | When it asks | Refusal |
| --- | --- | --- |
| `open_session` (`POST /uploads`, the route `se push` starts with) | Before any file is sent, when `body.task` is a valid task name (read-only, `claim=False`): refuses new task names in missing or unauthorized orgs while deferring existing-task (`latest is not None`) checks to finalize so identical-byte retries reach `index_prepared_bundle` | `TaskOrgRefused` (409) with the refusal message; no session or org row is created |
| `index_prepared_bundle`, the one-bundle call of `index_prepared_bundles` (`POST /bundles` and an upload session's `POST /uploads/{id}/finalize`, the two routes `se push` uses; repository imports, forks, fork updates, Harbor dataset publish, CLI ingest) | Only when a new version would be minted; identical bytes return the existing row as before | `TaskOrgRefused`, a `TaskIdentityInAuthoring`, so every caller's existing 409 or folder failure applies; `POST /bundles` and the upload finalize show its message, and Harbor dataset publish raises `PublicationRefused("task_identity_conflict", kind="task", detail=...)` |
| `create_or_resume_fork_draft` | When creating a named fork draft | `AuthoringConflict` (409) |
| `mint_task_from_revision`, new-task branch | When a new-task, fork or Skill2Env draft is sealed | `IllegalTransition` |

A fork-creation policy's checked organization is passed as `organization_id` into the first version insert, a new benchmark made in the same batch, and a builder-created new target benchmark, so the display-organization triggers cannot fill a different one after the check. A named fork draft stores it, its owner's first private save re-asks the policy as the draft's author and updates it, and the review seal carries a stored value without re-asking; a legacy fork draft with no stored organization re-admits at seal before the task insert. On the REST lane, the review decision route (`POST /review/submissions/{submission_id}/decision`) answers an amount-free 402 naming the contributor's refused fork rather than the reviewer when that seal refusal is `SpendRefused`, instead of approving the draft. Fork creation asks once per batch before copying; a new fork draft derives its bundle before locking and asks after identity collisions, org refusal and an exact resume, so those stay 409 or 200 without a decision. Ordinary edit saves, pushes and fork Updates do not ask.

For an existing `org/name`:

- An admin (`Role.ADMIN` or `Role.DEV`) may always add a version.
- Nobody else supersedes a canonical version: provenance `benchmark_reference`, which Harbor dataset publish writes, and not a fork, since forks copy their parent's provenance. Canonical publication stays current, even against the name's first author. Provenance is fixed at publication, so demoting the publisher later changes nothing.
- Otherwise the contributor of the name's first version, or a member of the org, may add a version. Anchoring on the first version means an earlier takeover cannot lock out the original author. A fork is the exception: it skipped membership to land in the org, so only its own author versions it, and org members cannot.

A version added to a fork's line keeps the fork's `forked_from_digest` and explicit `follow_origin` setting: `index_prepared_bundle` copies `forked_from_digest` from the line's previous version, a saved draft takes its base's, and both carry `follow_origin` forward from the supersede `UPDATE ... RETURNING` on the previous version, so a push stays a fork for the reward map, the parent's forks list and every other reader of `forked_from_digest` while keeping its per-fork update setting across concurrent writes. A push names no provenance, so `index_prepared_bundle` also copies the line's previous `provenance`: a fork of a `benchmark_reference` task stays benchmark-derived and unsellable, and the copy writes no review state, so the version stays a `draft`. A caller's own provenance (a fork's creation or Update, a dataset publish) wins over it; of those only an import, which passes no lineage, writes its state. The one lineage exception is a fork Update (`services/fork_updates.py`, `okf/datasets/custom-benchmarks.md`), which uses `extend_line=True` and copies `follow_origin` from the superseded version. An update normally takes the newer origin digest. When it keeps edits and the old version fails author lineage or publication checks, it retains the earlier parent and records the new origin in `fork_catchups`. That flag skips the occupied-name refusal forking applies, so the version lands on the fork's existing line. When a merge leaves the fork's digest unchanged, a successful Update records a `fork_catchups` row on the same version. [Update](../datasets/custom-benchmarks.md) refuses to replace that version's recorded source with a different one if its current ancestry blocks publication. For a version readable by everyone signed in, the files must stay unchanged and the proposed source must also pass the publication check. `org_refusal` still runs, and for an existing name it ignores the `fork` flag, so only the line's first author can add the version.

A signed-in writer can copy a `public_fork` without run rights to its source.
[ADR-0065](../adrs/adr-0065-private-forks.md) covers source access and publication.

For a new name:

- A fork that names no org lands in its parent's org when the caller may publish there (unclaimed, member or admin), and otherwise in the caller's own org, their user id (`fork_org`). Nobody chooses an org to fork, and no fork squats a name in a claimed org.
- A fork kept in an unclaimed parent org is never refused and claims nothing, since forks already refuse an occupied name. A fork into any other org follows the new-name rules below. `fork_task` passes the org reason through as `ForkRefused`.
- An org with no `orgs` row is never auto-created for an explicit org name, for admins either: `org_refusals` refuses with `Org '<org>' does not exist. Create it under Settings, Task orgs, or leave the org out to publish under your own.` Only two paths create an org: `POST /orgs` (Settings › Task orgs) and the writer's own org (`org == user_id`), which a bare task name defaults to (ADR-0106) and claims on first write (`claim=True`; `open_session` checks with `claim=False` without inserting the row). Both `POST /orgs` and an own-org claim apply one name rule (`org_name_problem`): a task identifier without `..`, so every claimed org can hold new-task and fork drafts. A non-admin cannot claim an org where another author has a task or an open new-task draft that is not a fork, even if the claimant has tasks there too, because the owner may version every task in the org. Forks never block a claim, since they cannot supersede. A name is a fork when any of its versions carries `forked_from_digest`. Orgs used by several authors before this guard stay unclaimed until an admin claims them through `POST /orgs`, and new versions of existing tasks in unclaimed orgs keep working under the existing-name rules above. Another user's id is never claimable, by admins either: every draft, bare upload, and fallback fork defaults to `org = user_id`, and ids are visible as `contributor_id`, so only that user claims it.
- In a claimed org, an admin or a member may publish.

Edit drafts of an existing task keep their own rule (`may_edit`): an edit share still lets a collaborator who is not an org member edit that one task. Every file an edit writes goes through the upload credential check, with no `allow` globs, so a finding refuses the write. Each decision takes an advisory lock on the org name, so two concurrent claims of one name end with one owner, and the second claimant gets a refusal rather than a key error. A writer deciding for several orgs takes their locks by name in one statement (`orgs.lock_orgs`): `org_refusals` does, and so does each batch of the legacy dataset import (`ingest.ingest_dataset`) before it indexes a task, so two such writers never hold one org each while waiting on the other.

## Members

A user is a member of an org through either of these:

- an `org_members` row (`owner` or `member`)
- an installation grant (`github_installation_grants`, written by `connect_github`) on the org's linked App installation (`github_installation_id`), verified within `GITHUB_MEMBERSHIP_LIFETIME` (30 days); `ix_github_installation_grants_installation` serves this lookup

GitHub's `/user/installations` lists every installation the user can reach: the Organization's members, and also outside collaborators on any one of its repositories. So a GitHub link admits both. Connecting GitHub under Settings › Repositories records the grant, and a reconnect refreshes it and marks the org list stale in the browser. After a GitHub App reinstall, which keeps the login but changes the installation, the owner unlinks and links again. The link keys on the installation id, not the login. Logins can be renamed and reused, and a new org under an old login gets a different installation. Someone who leaves the GitHub org stops counting once their grant is 30 days old.

## Settings › Task orgs

Each organization occupies one `Tile` in a wrapping `TileGrid`. A single organization keeps the same width limit as a group.

The tab's section id is `task-orgs` (`settings-sections.ts`) and its label is Task orgs, which leaves the Organizations name for billing organizations. `settings?section=organizations` now opens the billing Organizations tab ([Billing organizations](organizations.md#settings-organizations-step-3-sta-65)); `SECTION_ALIASES` is empty. Its in-app guide keeps the slug `settings-organizations`, because a new slug would add a second page beside the seeded one. The guide's title, text and target keys (`settings-task-orgs*`) change when an operator next runs Update and publish.

`/orgs` backs the section. All routes need the contributor role. Changes also need a browser session: an API key is refused (403, "this change takes a signed-in browser session, not an API key"), because membership outlives the key (TM-01). Only an owner changes an org (otherwise 409); an org the caller is not in is a 404:

- `GET /orgs` returns the caller's orgs with every member, plus the GitHub Organizations their grants name. `_members_by_org` reads the named members of every listed org in one query and the GitHub-linked members in one more, so the list runs the same statements for one org or many. It used to run one or two per org (`test_the_org_list_reads_the_same_whatever_the_number_of_orgs`). Each member's email reaches only that member (ADR-0010); everyone else sees names and roles, and a member with no saved name shows as "Unnamed", never by account id. The responses are `private, no-store`. The section shows only to roles that can write, since every route needs the contributor role. Since 2026-12-02 (STA-218) the section reads the same list over Zero too: `orgs`, `org_members` and
`github_installation_grants` are published by named columns; `organizations.named` and `organizations.github`
return only the orgs the viewer belongs to by a named row or a fresh Organization grant, and the page keeps
the grant's 30-day freshness with a one-shot local deadline. Only the viewer's own email is shown, from the
verified session; no email column is published, and a grant's repository list and GitHub user id stay out.
The Zero reads enforce the same contributor gate from the account's stored role, so a lab viewer gets no rows.
- `POST /orgs` claims an unused name under the same name rule. A taken name is a 409.
- `POST /orgs/{org}/members` adds a member by the email they signed in with, in any case, and only an account that can still sign in (`can_sign_in`: active, and no tombstoned identity). A deactivated or tombstoned account that shares the email is not a match and does not count as a second account. An email two accounts that can sign in share is refused by name rather than picking one. Its refusal says when no account has that email, and says when the only accounts cannot sign in, so an owner can tell those apart. This is accepted because owners are invited contributors (ADR-0010) and an added member is listed anyway.
- `DELETE /orgs/{org}/members/{user_id}` removes a named member. The last owner cannot leave. There is no owner promotion and no admin override yet, so an org whose only owner is gone is fixed by hand. A removed member's open draft still reserves its name, as any abandoned draft does.
- `PUT /orgs/{org}/github` links a GitHub Organization from the owner's own recent grants, storing its login for display and its installation id, or unlinks with null.

The section lists each connected GitHub Organization not yet linked, with a "Create org from <login>" button that claims the lower-cased login and links it in one step. If the link step fails, the org exists, the button goes away, and the owner links it from the org card. Each action clears the previous refusal, and editing a field clears its own.
