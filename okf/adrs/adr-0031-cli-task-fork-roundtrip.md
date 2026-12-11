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

## Consequences

A checkout failure can leave a private server fork. The error supplies
`se task pull <fork-uuid> <path>` to resume on the same version. If the
attempted path is occupied, the CLI suggests a vacant directory named after
the fork UUID or asks the caller to choose a path. Windows uses that relative
destination to keep the printed command copyable. An unconfirmed write
directs the caller to their existing forks before trying again, since each
POST can allocate another name. The server still refuses unrunnable versions
and legacy tarball sources.
