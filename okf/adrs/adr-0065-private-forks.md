---
type: adr
title: "ADR-0065: Forks start private"
description: "A new fork can stand alone or join a private benchmark. Publication is a later choice."
resource: "services/api/src/ge_api/services/forks.py"
tags: [adr, tasks, benchmarks, visibility]
status: stable
timestamp: "2026-12-18"
sources:
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/task_access.py"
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

## Open work

This change enforces the private start. Checking billing setup at creation
and giving the fork owner control over subsequent publication remain open.
Existing publication, membership edits and run returns keep their own rules.
