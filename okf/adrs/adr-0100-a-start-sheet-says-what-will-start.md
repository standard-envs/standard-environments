---
type: adr
title: "ADR-0100: A start sheet says what will start and what is missing"
description: "One function reads a task's files on request and says, line by line, what the site will start and what is missing, calling launch's own checks."
resource: "services/api/src/ge_api/services/start_sheet.py"
tags: [adr, tasks, harbor, cli]
status: stable
timestamp: "2026-12-25"
sources:
  - "services/api/src/ge_api/services/start_sheet.py"
  - "services/api/src/ge_api/routers/bundles.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "cli/src/ge_cli/_push.py"
  - "cli/src/ge_cli/main.py"
related:
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/source-image-approval.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1574"
---

# ADR-0100: A start sheet says what will start and what is missing

On 2026-12-24 the principal asked, for
[STA-1574](https://linear.app/standard-environments/issue/STA-1574), for a template for
uploading tasks, with a schema and requirements. A task could upload cleanly and still not
start as its author expected: a launcher script that an ordinary launch does not run, an
image no machine can pull, or a key nobody saved showed up only at launch or in a failed
trial.

## Decision

One server function reads a task's files and returns lines, each a heading, a sentence and,
on some, a fix. The headings are Containers, Before the agents, Launcher,
Agents, Images, Files for the grader and Keys.

- **Computed on read, stored nowhere.** There is no migration and nothing to rebuild when a
  check changes.
- **It refuses nothing.** A file it cannot read is a line, and an upload answers as it did
  before, with the sheet beside it.
- **Launch's rules are called, not copied.** A line that needs one of these asks the
  function launch itself uses, for the GCP Batch lane, so a change to it reaches both:

  | Line | Function |
  |---|---|
  | Images, and `main` of a task built on demand | `_admission_images`, `_approved_sources`, `registry_image_map` |
  | Approval rows to add or remove | `approval_difference` |
  | The recipe a Compose service builds from | `declared_compose_builds` |
  | A service's size, and whether it has one | `service_limits`, `compose_demand` |
  | One agent or a team, its fields, the time limit | `_has_team`, `authored_workflow`, `declared_task` |
  | Keys | `environment_fills`, `verifier_fills`, `_resolve_compose_image_interpolation`, `task_secret_choice`, `raw_judge_credential_admitted_for_job`, `contributor_authored_lineage` |

  Three rules are the sheet's own, written from Harbor's and Docker's: which image `main`
  runs when the task is not built on demand (with `docker_image` set, a Compose `image` or
  else that one; without it, a build), that a limit Compose sets on `main` replaces the one
  in `task.toml`, and when a health check counts as switched off.
- **A key is judged where it is named.** A saved token that `[verifier.env]` names goes to
  the grader alone; one that `[environment.env]` names with no default goes into Harbor's
  own process, which Compose reads too. So one name can be saved in one place and missing
  in another, and a Missing line says where. When that process and `[environment.env]` both
  hold a name, Compose uses the process's value (since the Harbor 0.32 pin).
- **Key state is the reader's own.** "Saved" and "missing" come from the Credentials of the
  person asking, after checking task-secret lineage admission for declared `TASK_SECRETS`
  names (such as `HF_TOKEN`). Stored sheets (`GET /tasks/{task_id}/start-sheet` and upload
  `ingest_response`) call `raw_judge_credential_admitted_for_job` with
  `kind=HARBOR_RUN_KIND` and `task_id`, matching worker launch. Pre-upload previews
  (`POST /bundles/start-sheet`) read the newest `Task.forked_from_digest` for the qualified
  `(org, name)` ordered by `Task.version` descending -- across all contributors when
  `principal.is_admin` is true (matching `orgs.org_refusals`), and filtered to
  `Task.contributor_id == user_id` for non-admins so another user's private fork is not
  revealed -- and check `contributor_authored_lineage` as a new private draft. When
  admission fails, the sheet returns `TASK_SECRET_REFUSAL` as the `Missing` fix with zero
  credential lookups. The route for a stored task answers only for a task that person can
  see.

| Where | What it reads |
|---|---|
| The upload answer, on both upload paths | The files just sent |
| `POST /bundles/start-sheet` | Files that are not uploaded, held in memory for the one answer |
| `GET /tasks/{task_id}/start-sheet` | The stored version |
| `se push` | The upload answer |
| `se task validate --start-sheet` | The unsent-files route; without the flag, validate sends the site nothing |

The unsent-files route qualifies a bare task name with the caller's ID in its
in-memory view before running Harbor's checks.

The unsent-files route takes what an upload takes: a signed-in contributor, an upload slot,
and the same size and path checks. It writes nothing to disk or the bucket. Past a view's
64 MiB of contents (`MAX_EXPANDED_VIEW_BYTES`) the sheet is the one "could not be read"
line.

`se` sends it the contents of `task.toml`, Dockerfiles and Compose files, and every other
file empty under its own name. The answer's `unread` lists the files a stored copy's view
reads (`bundle.named_files`) that came empty, such as a Compose recipe with another name.
`se` then sends once more, with those of them that hold anything. So the CLI has no Compose
reader of its own.

`GET /tasks/{task_id}/start-sheet` waits for one of the slots task pages are read in
(`MAX_CONCURRENT_PROJECTIONS`), since a very large task takes seconds of processor time.

The Launcher line says whether a launch runs the version's `start.sh`, by the same rule the
launch follows ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)): that only the person
who added the version can launch it, or how to set `launcher` where it does not run
(`launcher_line`). It does not say whether the reader is that person. A plain push sends no root `start.sh`, because Harbor's publishable
files leave it out. So `se` adds the line itself when a `start.sh` sits in or beside the
pushed folder, and the server says it only for a package's `team/launcher/start.sh`.

The dry start planned in STA-1574 is to write out what the gate's no-op run did under
three of these names, Containers, Before the agents and Files for the grader, with no run
of its own.

## What it does not say

- The sheet does not repeat launch's GPU and kernel, model and gateway, privileged grader or
  credit checks. Launch still makes them, so a sheet with no fix is not a promise of a start.
- A stored version's sheet cannot name a launcher that a plain push never uploaded.
- A draft has no sheet until it is a task version.
