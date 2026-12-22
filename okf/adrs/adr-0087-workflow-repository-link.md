---
type: adr
title: "ADR-0087: A workflow is linked to one repository and folder"
description: "A workflow names the connected repository and folder its refinement rounds work on; the link stores no commit, and each round reads the default branch's newest one once, when it starts."
resource: "services/api/src/ge_api/services/workflow_repositories.py"
tags:
  - adr
  - traces
  - repo-sources
  - refinement
status: stable
timestamp: "2026-12-22"
sources:
  - "services/api/src/ge_api/services/workflow_repositories.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "services/api/src/ge_api/routers/workflows.py"
related:
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/repo-sources.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1419"
  - "https://linear.app/standard-environments/issue/STA-1241/implement-production-version"
---

# ADR-0087: A workflow is linked to one repository and folder

## Status

Accepted on 2026-12-22 for [STA-1419](https://linear.app/standard-environments/issue/STA-1419).
The routes that set, read and remove the link are built, and the page that uses them
follows in its own change. No round reads the link yet: decision 6 is the rule for the
change that starts rounds from the app.

## Context

A refinement round proposes changes to files. The app knows a workflow's traces
([ADR-0079](adr-0079-live-agent-tracing.md): a workflow is a trace folder) and the
repositories a user connected through the GitHub App
([repository sources](../architectures/repo-sources.md)). Nothing said which of those
files a workflow's rounds are about.

## Decision

1. **One link per workflow.** `workflow_repositories` holds a workflow, a connected
   repository, a folder in it and when it was set. An empty folder is the whole
   repository. Linking again replaces the link.
2. **Both ends belong to the same person.** Only the workflow's owner sets or removes
   the link, and only to a repository they connected themselves. GitHub is read with
   the access of whoever connected the repository, so an admin, who can open anyone's
   connection elsewhere, cannot link one here.
3. **Readers see the name, not the connection.** Someone the workflow is shared with
   sees the repository's name and the folder. The connection's id goes to the owner only.
4. **Saving does not ask GitHub.** It checks the owner and the folder's form: every
   part has a name, and none is `.` or `..`. The branch moves after saving anyway, so
   whether the folder exists is a question for the round.
5. **Nothing shows without the refinement service**
   ([ADR-0086](adr-0086-refinement-service.md)). `GE_API_REFINEMENT_SERVICE_URL` is
   empty by default. Then a workflow's `refinement` is null, its page shows nothing
   about repositories, and the link's routes answer 404. A stored link is kept. The
   route that lists a repository's files stays on: it reads only the caller's own
   connection.
6. **A round picks its commit once.** The link stores no commit. When a round starts,
   the app reads the newest commit of the default branch, and every job of that round
   uses it. The app takes the repository and folder from the link, never from the
   service's request. A push between two rounds changes what the next one starts from.

## What happens to the link

| Event | Link | Next round |
| -- | -- | -- |
| The owner unlinks | removed | stops: no repository linked |
| The repository is removed in Settings | removed with it, and open pages update | stops: no repository linked |
| The App is uninstalled, or loses the repository | kept | stops until it is connected again |
| The repository is renamed | kept, by GitHub's id | runs |
| The owner loses access on GitHub | kept | stops: no access |
| The default branch changes | kept | runs from the new branch |
| The folder is moved or deleted | kept | stops, naming the folder and commit |
| The workflow is deleted | removed; the repository stays connected | none |

## Alternatives considered

- **Store the commit when linking.** Rounds would keep starting from old files after
  the first merged change, until the owner linked again.
- **Columns on `trace_folders`.** Every trace read would carry them, and removing a
  repository would have to clear them. A row of its own goes with either end.
- **Keep the link when its repository is removed.** It would point at a connection
  that no longer exists, and connecting the repository again makes a new one.
- **Check the folder with GitHub on saving.** It would make saving fail when GitHub
  does, and prove nothing about the commit a later round reads.

## Consequences

- A repository removed and connected again has to be linked again.
- A folder that is not there is found when a round starts, not when it is picked.
- GitHub cuts the file list of a very large repository short. The picker then says so
  and offers the whole repository only.
