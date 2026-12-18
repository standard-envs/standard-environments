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
`POST /forks` for it. The server checks run access and creates a private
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
per batch after source authorization and before any copy, and once when a new
fork draft is created or first minted (the mint resolves it again as the draft's
author). The policy returns the checked organization, carried into the first task
insert, or raises `SpendRefused`; REST answers an amount-free 402 and the builder
rolls back its new benchmark instead of retrying per parent. A build that drops
a parent on a per-parent `ForkRefused` retries the remaining list as a new batch,
asking the policy once for that retried batch; a policy refusal is never
retried. A deployment policy must be a side-effect-free decision or idempotent
per call, and its refusal reason is user-facing and amount-free. A new named
draft checks identity collisions and org refusal before asking the policy, so
those stay 409 and an exact resume returns 200 without a decision; a batch asks
after source authorization and before copies, so a refusal answers 402 before a
later per-parent collision. The review seal does not re-admit a fork draft; the
owner's first private save does. With no policy bound creation is unchanged.

## Consequences

A checkout failure can leave a private server fork. The error supplies
`se task pull <fork-uuid> <path>` to resume on the same version. If the
attempted path is occupied, the CLI suggests a vacant directory named after
the fork UUID or asks the caller to choose a path. Windows uses that relative
destination to keep the printed command copyable. An unconfirmed write
directs the caller to their existing forks before trying again, since each
POST can allocate another name. The server still refuses unrunnable versions
and legacy tarball sources. A policy-bound operator fork requires an existing
signable user and a runnable source, and exits 2 on refusal; the unbound
development command keeps creating its missing admin.
