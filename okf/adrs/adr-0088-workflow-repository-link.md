---
type: adr
title: "ADR-0088: A workflow is linked to one repository and folder"
description: "A workflow names the connected repository and folder its refinement rounds work on; the link stores no commit, and each round reads the default branch's newest one once, when it starts."
resource: "services/api/src/ge_api/services/workflow_repositories.py"
tags:
  - adr
  - traces
  - repo-sources
  - refinement
status: stable
timestamp: "2026-12-26"
sources:
  - "services/api/src/ge_api/services/workflow_repositories.py"
  - "services/api/src/ge_api/services/refinement_jobs.py"
  - "services/api/src/ge_api/services/repo_sources.py"
  - "services/api/src/ge_api/db/tables/traces.py"
  - "services/api/src/ge_api/routers/workflows.py"
related:
  - "okf/adrs/adr-0079-live-agent-tracing.md"
  - "okf/adrs/adr-0086-refinement-service.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/repo-sources.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1419"
  - "https://linear.app/standard-environments/issue/STA-1619"
  - "https://linear.app/standard-environments/issue/STA-1635"
  - "https://linear.app/standard-environments/issue/STA-1241/implement-production-version"
---

# ADR-0088: A workflow is linked to one repository and folder

## Status

Accepted on 2026-12-22 for [STA-1419](https://linear.app/standard-environments/issue/STA-1419).
Setting, showing and removing the workflow link are built. The app reads the link when
it admits a round's first job ([ADR-0092](adr-0092-refinement-job-admission.md)), as
decision 6 says. Updated on 2026-12-26 for
[STA-1635](https://linear.app/standard-environments/issue/STA-1635) (part of
[STA-1619](https://linear.app/standard-environments/issue/STA-1619)) to add explicit
per-lane link storage (`workflow_lane_repositories`) and exact-scope lookup behind the
existing services. STA-1637 wires the API, admission, custom-start form and repository
status messages. STA-1638 carries the scope through the hosted adapter. STA-1639 adds
owner lane link, change and clear controls and read-only viewer display in Loop settings.

## Context

A refinement round proposes changes to files. The app knows a workflow's traces
([ADR-0079](adr-0079-live-agent-tracing.md): a workflow is a trace folder) and the
repositories a user connected through the GitHub App
([repository sources](../architectures/repo-sources.md)). Nothing said which of those
files a workflow's rounds are about.

## Decision

1. **Explicit link per target, with no fallback.** `workflow_repositories` holds one
   workflow-wide link per workflow (`PRIMARY KEY (workflow_id)`) so existing upserts
   (`ON CONFLICT (workflow_id)`), default unlinks and reads stay compatible through
   rolling deployment. `workflow_lane_repositories` holds one explicit link per
   `(workflow_id, lane)` (`lane <> ''`), with the same `folder_inside_repository` check
   and cascade foreign keys from `trace_folders` and `repo_sources`. An empty folder is
   the whole repository. Linking again replaces that scope's link. An omitted or empty
   lane targets `workflow_repositories`; any other lane string is validated with
   `clean_lane` (rejecting whitespace-only values and invalid names before selecting a
   table) and targets `workflow_lane_repositories` alone. A lane with no row in
   `workflow_lane_repositories` — absent, unlinked or disconnected — has no repository
   and never falls back to `workflow_repositories` or any other source. Sending data
   through `se` stays independent of GitHub App repository linking.
2. **Both ends belong to the same person.** Only the workflow's owner sets or removes
   a workflow or lane link, and only to a repository they connected themselves. GitHub
   is read with the access of whoever connected the repository, so an admin, who can
   open anyone's connection elsewhere, cannot link one here. A stored link row alone
   does not prove current GitHub write access; live GitHub checks remain authoritative
   at admission and token minting.
3. **Readers see the name, not the connection.** Someone the workflow is shared with
   sees the repository's name and folder for workflow and lane links alike. The
   connection's id (`source_id`) goes to the owner only. The folder detail sends
   `refinement.repository` for the workflow-wide link and `refinement.lane_repositories`
   keyed by lane. The owner can add `?lane=<name>` to both repository mutation routes.
   Custom Start shows the selected run's lane repository, including for a restored
   selection. Workflow and lane pages and custom requests use the exact lane for
   repository status messages. The master uses the workflow link.
4. **Saving does not ask GitHub.** It checks the owner and the folder's form: every
   part has a name, and none is `.` or `..`. The branch moves after saving anyway, so
   whether the folder exists is a question for the round.
5. **No page shows a link without the refinement service**
   ([ADR-0086](adr-0086-refinement-service.md)). `GE_API_REFINEMENT_SERVICE_URL` is
   empty by default. Then a workflow's `refinement` is null, and its page names no
   repository and shows `"—"` for Target in Loop settings (STA-1632). Since STA-1775
   ([ADR-0110](adr-0110-staged-loop-settings.md)) the link's routes work without the
   service, and the folder detail has the links in `repository_links`, by the rules of
   decision 3. The route that lists a repository's files stays on: it reads only the
   caller's own connection.
6. **A round picks its commit once.** The link stores no commit. When a round starts,
   the app reads the newest commit of the default branch, and every job of that round
   uses it. The app selects the repository and folder from the exact scope. A service
   request can state which target it expects, and the app checks it against its own
   rows. A push between two rounds changes what the next one starts from.

## What happens to the link

| Event | Link | Next round |
| -- | -- | -- |
| The owner unlinks a workflow or lane | that scope's row is removed; other scopes stay | stops for that scope: no repository linked (no fallback) |
| The repository is removed in Settings | matching workflow and lane rows cascade-delete, and each affected workflow is notified once | stops for each affected scope: no repository linked (no fallback); pinned rounds report disconnected |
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
