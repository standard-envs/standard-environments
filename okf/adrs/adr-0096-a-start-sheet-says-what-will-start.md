---
type: adr
title: "ADR-0096: A start sheet says what will start and what is missing"
description: "One function reads a task's files on request and says, line by line, what the site will start and what is missing, calling launch's own checks."
resource: "services/api/src/ge_api/services/start_sheet.py"
tags: [adr, tasks, harbor, cli]
status: stable
timestamp: "2026-12-24"
sources:
  - "services/api/src/ge_api/services/start_sheet.py"
  - "services/api/src/ge_api/routers/bundles.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "cli/src/ge_cli/_push.py"
  - "cli/src/ge_cli/main.py"
related:
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/source-image-approval.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1574"
---

# ADR-0096: A start sheet says what will start and what is missing

On 2026-12-24 the principal asked, for
[STA-1574](https://linear.app/standard-environments/issue/STA-1574), for a template for
uploading tasks, with a schema and requirements. A task could upload cleanly and still not
start as its author expected: a launcher script that the site never runs, an image no
machine can pull, or a key nobody saved showed up only at launch or in a failed trial.

## Decision

One server function reads a task's files and returns lines, each a heading, a sentence and,
on some, a fix. The headings are Containers, Before the agents, Launcher,
Agents, Images, Files for the grader and Keys.

- **Computed on read, stored nowhere.** There is no migration and nothing to rebuild when a
  check changes.
- **It refuses nothing.** A file it cannot read is a line, and an upload answers as it did
  before, with the sheet beside it.
- **Launch's checks are called, not copied.** The image reading and pull policy, the image
  approvals, the published copy of a local image, the hosted team fields, the names a saved
  token fills and the choice of that token are the functions launch uses, for the GCP Batch
  lane.
- **Key state is the reader's own.** "Saved" and "missing" come from the Credentials of the
  person asking. The route for a stored task answers only for a task that person can see.

| Where | What it reads |
|---|---|
| The upload answer, on both upload paths | The files just sent |
| `POST /bundles/start-sheet` | Files that are not uploaded, held in memory for the one answer |
| `GET /tasks/{task_id}/start-sheet`, shown on the task page and per imported task | The stored version |
| `se push` | The upload answer |
| `se task validate --start-sheet` | The unsent-files route; validate sends nothing without the flag |

The unsent-files route takes what an upload takes: a signed-in contributor, an upload slot,
and the same size and path checks. It writes nothing to disk or the bucket: the API's one
writable folder is a small in-memory mount, and past a view's 64 MiB of contents
(`MAX_EXPANDED_VIEW_BYTES`) the sheet is the one "could not be read" line. `se` sends it the contents of `task.toml`, Dockerfiles
and Compose files, and every other file empty under its own name.

A plain push sends no root `start.sh`, because Harbor's publishable files leave it out. So
`se` adds the launcher line itself when a `start.sh` sits in or beside the pushed folder.
The server says it only when the stored files hold one, such as a launcher package's
`team/launcher/start.sh`.

The dry start planned in STA-1574 is to write out what the gate's no-op run did under
three of these names, Containers, Before the agents and Files for the grader, with no run
of its own.

## What it does not say

- The sheet does not repeat launch's GPU and kernel, model and gateway, privileged grader or
  credit checks. Launch still makes them, so a sheet with no fix is not a promise of a start.
- After a plain push, the task page and a repo import cannot name a launcher that was never
  uploaded.
- A draft has no sheet until it is a task version.
