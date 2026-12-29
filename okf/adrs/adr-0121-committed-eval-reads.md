---
type: adr
title: "ADR-0121: A committed eval is read at the default branch's newest commit"
description: "The Eval library reads an eval's committed files through its owner's own repository connection, at the default branch's newest commit only."
resource: "services/api/src/ge_api/services/eval_tree.py"
tags:
  - adr
  - evals
  - repo-sources
status: stable
timestamp: "2026-12-29"
sources:
  - "services/api/src/ge_api/services/eval_tree.py"
  - "services/api/src/ge_api/routers/repo_sources.py"
related:
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/adrs/adr-0088-workflow-repository-link.md"
  - "okf/architectures/repo-sources.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1875"
  - "https://linear.app/standard-environments/issue/STA-1899"
---

# ADR-0121: A committed eval is read at the default branch's newest commit

## Context

The refinement service keeps the files each eval build made
([ADR-0086](adr-0086-refinement-service.md)). Once a build is published, people edit
the eval in its repository. The Eval library has to show that current version beside
the original one. The app, not the service, holds the repository connections.

## Decision

1. **The caller names a publication, not a connection.** It sends the receipt's
   `evals/<name>` folder and GitHub repository id. A receipt from before ids were kept
   has only the repository's name. The app finds the repository among those the caller
   connected.
2. **Only the owner reads.** GitHub is asked with the access of whoever connected the
   repository, so an admin gets the same 404 as anyone else, as in
   [ADR-0088](adr-0088-workflow-repository-link.md). GitHub is also asked whether the
   owner can still read it.
3. **Only the default branch's newest commit is read.** Another `revision` is refused
   with 409. GitHub serves the commits of forks and unmerged branches through the
   repository too, so any commit id would open files nobody merged.
4. **A file is chosen from the list.** It is read by the blob id Git gave for it, so a
   path in the request never reaches GitHub.
5. **No database connection waits for GitHub.** The session commits once the repository is
   found, and again after GitHub confirms the owner, so slow answers do not use up the pool.

## Alternatives considered

- **Read any commit id.** An open page would survive a push, but point 3 is why not.
- **Read the receipt from the service first.** The caller could then name no other
  eval, but they already own the repository, and each read would wait on two services.
- **Limit how many files a user reads at once.** No incident calls for it (Code rule 12).

## Consequences

- After any push to the default branch, an open page has to list the eval again
  (wired on `/tasks/eval-library/[taskId]` via `fetchCommittedEvalTree` /
  `fetchCommittedEvalFile` and **Reload current files** in STA-1899).
- An eval whose pull request is not merged yet reads as 404.
- A repository's new name is stored even when the read then fails.
