---
type: adr
title: "ADR-0014: Private Means Everyone in the Organization"
description: "A private run, task or benchmark is visible to everyone in its organization; a person is in at most one shared organization, and everything they launch is filed there without a choice."
resource: "services/api/migrations/versions/20261208_one_shared_organization.py"
tags:
  - adr
  - identity
  - organizations
  - visibility
timestamp: "2026-12-07T22:00:00Z"
status: stable
sources:
  - "services/api/migrations/versions/20261208_one_shared_organization.py"
  - "services/api/migrations/versions/20261208_task_organization.py"
  - "services/api/migrations/versions/20261208_member_access_keys.py"
  - "services/api/migrations/versions/20261208_organization_runs.py"
  - "services/api/src/ge_api/services/benchmark_access.py"
  - "services/api/src/ge_api/services/identity.py"
  - "services/api/src/ge_api/services/launch_organization.py"
  - "services/api/src/ge_api/services/organization_access.py"
  - "services/api/src/ge_api/services/organizations.py"
  - "services/api/src/ge_api/routers/organizations.py"
related:
  - "okf/architectures/organizations.md"
  - "okf/architectures/run-submission.md"
  - "okf/adrs/adr-0010-invite-only-hosted-dev.md"
depends_on:
  - "okf/architectures/organizations.md"
---

# ADR-0014: Private Means Everyone in the Organization

## Status

Accepted, and built in four PRs (STA-598).

| PR | What it builds |
| --- | --- |
| 1 | One shared organization per person, with launches filed there |
| 2 | Tasks and benchmarks record their organization |
| 3 | Members see and run the organization's private tasks and benchmarks |
| 4 | Members see each other's private runs |

## Date

2026-12-07

## Context

People who work together need to see each other's private work. Until now private meant one
person, and a shared [billing organization](../architectures/organizations.md) decided only
who pays. An account could be in any number of them, its launches were filed under its
personal one, and a launch request could name another, though no page sent one.

If private work is to be visible to an organization, each piece of work needs exactly one,
and a person has to know which without choosing it at every launch.

## Decision

1. **Public is everyone; private is everyone in the organization.** This covers runs, tasks
   and benchmarks. In a one-person organization, private is that person.
   - Members see and run each other's private tasks and benchmarks, and may fork the tasks.
     Editing and deleting stay with whoever made one and anyone they gave edit access.
     Starting a task's gate or Harbor checks stays with its author and admins.
   - Members open each other's runs and run groups there. A run opens when its task is the
     organization's or public. A group opens when every task and every remaining run does,
     and its benchmark, if it has one, is the organization's or public.
     [STA-1525](https://linear.app/standard-environments/issue/STA-1525) excludes purged
     runs from this check on Docker, GKE and GCP Batch.
   - Members cannot cancel, retry or delete a teammate's run, or open its raw run folder. They
     can add a judge to a group, as anyone who can see it can.
   - A run of a private task from outside the organization stays private, even when a teammate
     can open that task because it was shared with them by name.
   - A leaderboard counts, for each member, the groups they can open.
   - **A retry stays with its group.** A group's runs, and the regrades that replace its
     grades, go by the group's organization, whoever starts them and whoever pays. Someone who
     has left and retries a group they launched there is billed for the retry, and the
     organization still sees it. A retry of a group launched before joining stays private,
     even when the organization pays for it.
   - Private means everything that is not public. A task shared with named people is private,
     and so is one listed but not yet accepted.
   - A fork belongs to whoever made it, and to their organization (decision 6). Someone
     removed keeps their forks.
   - Each task goes by its own organization, whatever benchmark holds it. A member's earlier
     private task stays theirs inside the organization's benchmark.
   - Archiving a benchmark, or starting to delete it, closes it to members. Its tasks stay
     open to them.
   - Still hidden from members: drafts, owner-only runs, generated tasks that have not
     passed security review, and private analysis reports.
   - Someone who joins sees the organization's private work at once, including work from
     before they joined. Their own earlier work stays private to them, and so does a later
     run of an earlier private task, though the organization pays for that run.
   - Someone removed stops seeing the others' private work at once. They still see what they
     made, and the organization keeps it too.
2. **A person is in at most one shared organization.** Creating or accepting a second is
   refused with a 409. A trigger on `organization_members` enforces it, so two requests at
   once cannot both pass. Sending an invitation is not refused: the person invited may leave
   their organization first. Their personal organization, and `internal` for an admin or dev,
   do not count.
3. **Launches are filed without a choice.** A launch goes to the launcher's shared
   organization, or to their personal one if they are in none. An admin's or dev's goes to
   `internal` as before. No request or API key can name another. One SQL function,
   `launch_organization`, decides this for every kind of launch.
4. **Earlier work keeps its organization.** Nothing already filed moves when its owner joins
   or leaves. A retry or rerun stays with its source's organization while its submitter may
   still use it, so a rerun of a run from before joining stays personal.
5. **Nobody joins until they click Accept.** The routes that create an organization, invite,
   accept, decline and change members belong to a build that manages organizations; this
   repository has none since STA-1061 slice 1.12, and keeps the trigger of decision 2 and the
   read rules of decision 1. A first sign-in joins nothing. A signed-in person
   sees the invitations sent to their email in Settings → Organizations, with the
   organization's name and who sent each, and clicks Accept or Decline. Both need an email
   WorkOS has verified. Any owner may invite any email. The 201 is the same whether or not the
   email has an account, and an email a member holds is a 409 "already a member". An
   invitation waits 7 days and then expires (STA-64), is used once, and only the invited
   email can take it; an owner can invite that email again once it has expired, been
   declined or been withdrawn. Until 2026-12-12
   ([STA-830](https://linear.app/standard-environments/issue/STA-830), decision D1 on
   [STA-65](https://linear.app/standard-environments/issue/STA-65)), a first sign-in joined
   the one invitation waiting for its email, and inviting an email with no account answered
   409 unless the platform owner sent it.
6. **A task or benchmark belongs to the organization it was made in.** The database fills its
   `organization_id` when the row is added, by the rule launches use. Joining, leaving and
   editing never change it. A new version keeps its task's organization, and a fork gets its
   maker's. An empty value means the row is its maker's own or a catalog task. Rows from
   before the column existed are empty.
   - A task counts as made when it is first saved. A draft begun before joining and first
     saved after is the organization's, and so is a new task from a repository imported
     before joining.
   - `ge ingest` marks a task as catalog only after adding it, so a brand-new one gets its
     admin's `internal`. Catalog tasks are public, so nobody sees a difference.

## Alternatives considered

- **Choose an organization at each launch.** The API for this was built and no page used it.
  Removed: with one shared organization there is nothing to choose, and a wrong choice would
  show private work to the wrong people.
- **Refuse the invitation instead of the join.** The inviter would learn that the email is in
  another organization, and an invitation to someone about to leave could not be sent.
- **Check for a second organization in the API alone.** Two requests at once could both pass
  the check before either committed.
- **Keep joining at first sign-in.** Once anyone can sign up, a stranger could make an
  organization, invite someone's email, and have that person filed into it, unseen, at their
  first sign-in. Their launches would stay there after they left.

## Consequences

- Someone who makes an organization alone can leave it and join another. Leaving withdraws its
  pending invitations. Its row stays with nobody in it, because runs and bills name it, and
  nobody can join it again.
- Someone already in two when the trigger was added would stay in both, and file under the one
  they joined first. On 2026-12-07 production had no shared organizations.
- **A shared organization can be left with no owner who can sign in.** The API refuses a
  change that leaves no such owner, but WorkOS can still delete the last owner's account.
  Then members can still leave, and nobody can invite, change a role or remove anyone. Nothing
  fixes this yet; a platform-owner "make owner" action waits for a suspend button, if suspend
  is ever wanted (decision D2 on STA-65, 2026-12-12).
- **A retry a former member paid for stays visible** to the organization of its group, as
  decision 1 says. This was confirmed on 2026-12-12 (decision D3 on STA-65).
- `account_profile_rows.last_launch_organization_id` went unused. Revision `d3e0b6d02a41`
  (STA-748) drops it while the deployed model still maps it, safe because no deployed query
  selects or writes it, and migrations run before the deploy.
