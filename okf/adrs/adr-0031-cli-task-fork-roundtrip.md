---
type: adr
title: "ADR-0031 CLI task fork roundtrip"
description: "Create a personal fork through the task API and check out its immutable version."
resource: "cli/src/ge_cli/_task_io.py"
tags: [adr, tasks, cli]
timestamp: "2026-12-11T00:00:00Z"
status: stable
sources:
  - "cli/src/ge_cli/_task_io.py"
  - "cli/src/ge_cli/_task_archive.py"
  - "cli/src/ge_cli/main.py"
  - "services/api/src/ge_api/routers/forks.py"
  - "services/api/src/ge_api/services/forks.py"
covers:
  - "cli/tests/test_task_fork.py"
links:
  - "https://linear.app/standard-environments/issue/STA-783"
---

# ADR-0031 CLI task fork roundtrip

## Context

The task identity in `task.toml` determines the version line that `se push`
writes. A contributor who wants to edit a canonical task needs a personal
copy with the identity and lineage assigned by the platform.

## Decision

`se task fork` resolves a visible task version to a UUID and submits one
`POST /forks` for it. The server checks fork access (`forkable_to`: runnable
tasks or owner-published forks) and creates a private
version under the contributor's user ID. The CLI prints the returned name,
version, and UUID as soon as the write is confirmed. It downloads that UUID
through the existing archive endpoint and verifies the server-written task
identity before publishing the local directory. Keeping that identity lets an
ordinary changed `se push` add a version to the private fork.

An explicit destination must be vacant before the POST. When omitted, the
destination uses the server's fork name and is checked during checkout.

Each fork creation runs under one optional deployment policy, accepted as
`fork_admission=` by `ge_api.main.create_app` and `ge_api.cli.main` and bound for
the request or command. `admit_fork` in `ge_api.services.fork_admission` runs once
per batch after source authorization and before any copy, once when a new fork
draft is created, and once when its owner first mints it as the draft's author.
The policy returns the checked organization, carried into the first task insert
and any new benchmark made in the batch, or raises `SpendRefused`; REST answers
an amount-free 402 and the builder rolls back any new benchmark instead of
retrying per parent. A named draft stores the checked organization, its owner's
first private save re-asks and updates it, and the review seal carries a stored
value without re-asking; a legacy draft with no stored organization re-admits at
seal, and the REST review decision route
(`POST /review/submissions/{submission_id}/decision`) answers an amount-free 402
naming the contributor's fork when that policy refuses. A build that creates a new target benchmark asks once
before making it and passes that decision into the first fork batch; when a
parent's own `ForkRefused` drops it, `_fork` retries the remaining list as a new
batch and asks the policy once for that retry. A policy refusal is never retried.
A deployment policy must be a side-effect-free decision or idempotent per call,
and its refusal reason is user-facing and amount-free. A new named draft derives
its bundle before locking, then checks identity collisions, org refusal and exact
resume before asking the policy, so those stay 409 and exact resume returns 200
without a decision; it asks after those checks and before inserting the draft.
A batch asks after source authorization and before copies, so a refusal answers
402 before a later per-parent collision. With no policy bound creation is
unchanged.

The clients show a refusal as the server words it, and the CLI words a list of refused fields as `<field>: <message>` (the message alone when no field is named), joined by `; ` (`detail_text`, `cli/src/ge_cli/_push.py:1141-1152`; field and message at `_push.py:1158-1160`). The clients add no billing check of
their own. `se task fork` prints `error: task fork refused: <reason>` for a 402
on the write, exits 2 and downloads nothing. `_raise_fork_refusal` adds a
period only when the detail does not already end in `.`, `!`, `?` or `…`. When the write
succeeded and the archive request is refused, `se task fork` prints the fork's UUID, the
paid-download refusal from `archive_error_detail` and the `se task pull <uuid>`
command. Fork to edit and the fork dialog show the error `forkTasks` throws,
whose message is the response's `detail` text.

## Consequences

A checkout failure can leave a private server fork. The error supplies
`se task pull <fork-uuid> <path>` to resume on the same version. If the
attempted path is occupied, the CLI suggests a vacant directory named after
the fork UUID or asks the caller to choose a path. Windows uses that relative
destination to keep the printed command copyable. An unconfirmed write
directs the caller to their existing forks before trying again, since each
POST can allocate another name. The server still refuses un-forkable versions
(such as View-only benchmark shares and returned forks) and legacy tarball
sources. A policy-bound operator fork requires an existing signable user and a
forkable source (`forkable_to`), and exits 2 on refusal; the unbound development
command skips both checks, keeps creating its missing admin, and forks without
a fork-access check.
