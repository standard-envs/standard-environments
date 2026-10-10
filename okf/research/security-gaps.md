---
type: research
title: "Known security gaps to come back to"
description: "Security gaps found in review or by hand that are real but not yet fixed, each with its evidence, who it affects and the proposed fix."
tags: [security]
status: draft
sources:
  - id: bundle-indexer
    resource: "services/api/src/ge_api/services/bundles.py"
  - id: fork-guard
    resource: "services/api/src/ge_api/services/forks.py"
  - id: task-listing
    resource: "services/api/src/ge_api/routers/tasks.py"
generated:
  by: "claude/security-gaps"
  at: "2026-10-10T21:30:00Z"
---

# Known security gaps to come back to

Each entry is a gap that can happen on this deployment and is not fixed yet. An entry leaves this note in the PR that fixes it. Aikido's dependency findings are in `okf/research/aikido-2026-10-05.md`.

## 1. A push can take over another user's task name

Raised by Codex's security review on PR 804 (repository imports), 2026-10-10. Not introduced there.

**What happens.** A task's identity is the `org/name` its `task.toml` declares, and the author chooses it freely. `index_prepared_bundle` (`bundles.py`) gives a new bundle the next version of that name and marks the previous version superseded (`bundles.py:784`), with no check on who owns the name. The default task list hides superseded versions (`routers/tasks.py:221` and `:304`). The new version is private to its author, so for everyone else the original task disappears from listings. Its runs and its row are untouched.

**Who can do it.** Any contributor, through every path that indexes a bundle: `POST /bundles` (`ge push`) and repository imports. An import writes every folder of a repository in one request. Only invited contributors can push, so the likelier cause is an accident, such as a catalog task folder copied into a repository without renaming it.

**The rule already exists for forks.** `forks.py:249` refuses to fork into an occupied name: "A fork never lands as version N+1 of somebody else's task", for exactly this reason.

**Proposed fix.** In `index_prepared_bundle`, refuse a new version of an `org/name` whose newest version another user contributed. Every indexing path then gets the rule at once. This is a new refusal, so it waits for the principal's yes.
