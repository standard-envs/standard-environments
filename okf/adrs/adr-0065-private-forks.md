---
type: adr
title: "ADR-0065: Forks start private"
description: "A new fork can stand alone or join a private benchmark. Publication is a later choice."
resource: "services/api/src/ge_api/services/forks.py"
tags: [adr, tasks, benchmarks, visibility]
status: stable
timestamp: "2026-12-28"
sources:
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/task_access.py"
  - "services/api/src/ge_api/services/visibility.py"
  - "services/api/src/ge_api/services/task_keys.py"
  - "services/api/migrations/versions/20261221_public_fork.py"
  - "web/src/contracts/index.ts"
  - "web/src/data/authoring-client.ts"
  - "web/src/data/client.ts"
  - "web/src/app/(app)/tasks/[id]/workbench.tsx"
  - "services/api/src/ge_api/services/review.py"
  - "web/src/components/fork-dialog.tsx"
related:
  - "okf/adrs/adr-0014-private-means-organization.md"
  - "okf/adrs/adr-0031-cli-task-fork-roundtrip.md"
  - "okf/datasets/custom-benchmarks.md"
links:
  - "https://linear.app/standard-environments/issue/STA-981"
---

# ADR-0065: Forks start private

## Decision

The December 18, 2026 publishing decision on
[STA-981, item 2](https://linear.app/standard-environments/issue/STA-981)
allows a registered user with billing set up to fork a task they can run
without asking its owner. The fork starts private. Its owner decides when
to make it public.

## Why the destination matters

Membership in a live public benchmark gives signed-in users access to
approved member tasks even when their stored visibility is private.
An admin could previously create a fork and expose it in the same request
by choosing a published benchmark they owned.

## Enforcement at creation

A contributor, admin or dev can use `POST /forks` without a benchmark,
create a private benchmark, or choose a live private benchmark they own.
The service rechecks source execution access and reads the destination
under the lock it shares with publication. If the destination is published,
the request returns 409 before copying a task. Earlier requests in a
multi-request selection keep their results. The dialog filters by
visibility because admins retain other editing rights on public benchmarks.

The [CLI](adr-0031-cli-task-fork-roundtrip.md) uses the same operation
without a benchmark. A named fork draft first becomes a task on save.
Both paths keep the parent digest and provenance and give the new task
its maker's organization under [ADR-0014](adr-0014-private-means-organization.md).
Private work can reach teammates and named benchmark recipients under the
existing access and security approval rules. A View grant alone does not
let a recipient fork the task.

Fork to edit, the fork dialog and `se task fork` show a refusal from the
creation policy as the server words it; see ADR-0031.

## Publishing one version

Open a private fork in the workbench and choose **Publish fork** (owner with
write capability). Anyone signed in can find that version through task search
and read it, including its files. **Unpublish fork** removes this catalog
grant. Publication gives no editing or execution rights. Forking the version
requires a separate right to run it (`runnable_to`). To edit a published
version through the private save flow, unpublish it first. A new fork version
starts private.

`PATCH /tasks/{task_id}/visibility` locks the version and checks its
contributor and parent digest before moving between `private` and
`public_fork`. Even an operator needs to own the version. On publication
(`visibility = public_fork`), `fork_lineage_publishable` in `visibility.py`
walks `tasks.forked_from_digest` and requires every non-signed-in-readable
ancestor to be owned by the publisher, stopping at any approved ancestor
already readable by every signed-in account (`benchmark`, accepted `listed`,
`public_fork`, `returned_fork`, or a live published benchmark's approved
`public_member`) and failing closed on missing or cyclic ancestors.
Unpublishing back to `private` skips this ancestor check so owners can always
withdraw publication. A hidden task returns 404. A visible task returns 403
for an unauthorized change, a missing fork parent digest, a nonpublic foreign
or missing/cyclic ancestor on publication, a move directly between publication
and a different sharing state, or a missing security approval on publication.
The task list and workspace clients both decode `public_fork` using
`TASK_VISIBILITIES`. The database enforces lineage. Revision `c2ecf5e0a471` adds the label
and updates the [stored read keys](../architectures/zero-display-sync.md).
Publishing a fork preserves author-scoped on-demand source-build admission
(`owner_trust.TRUSTABLE_VISIBILITY`) for execution-authorized users. Forking an
unreviewed foreign task (for example through shared-org or benchmark-Edit access)
does not grant raw non-proxied judge credentials ([ADR-0066](adr-0066-grader-credential-boundary.md)),
`start.sh` launch or `start-env` access ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)),
or `TaskOwnerTrust` / `privileged_verifier_approved` receipts
(`contributor_authored_lineage` in `owner_trust.py`) until the copy is accepted
in review.

These rules apply across Docker, GKE and GCP Batch. The grant creates
no benchmark membership or public-site listing and exposes no run results.
Unpublishing preserves the following independent access paths.

- The contributor and platform operators can still read the version.
- Shared organization members and named benchmark recipients retain their
  access, subject to generated-task security approval. A benchmark owner
  also holds the stored benchmark key for approved members.
- A live published benchmark opens its approved members to signed-in
  readers. A separate site listing can show its members to visitors.
- Returning runs to a still-curated parent lets signed-in users read the
  fork and can make completed graded runs visible to visitors.

Direct task shares apply in share-scoped states. Returning to private
leaves those grants dormant. Publication leaves benchmark calculations,
review outcomes and marketplace listings unchanged.

## Open work

Checking billing setup at fork creation remains open.
