---
type: adr
title: "ADR-0106: Default bare task names on authenticated uploads"
description: "Authenticated uploads qualify a bare task name before computing the Harbor digest."
status: stable
timestamp: "2026-12-27"
tags: [adr, tasks, authoring, harbor]
resource: "packages/ge-cli-core/src/ge_cli_core/harbor/task_identity.py"
sources:
  - "packages/ge-cli-core/src/ge_cli_core/harbor/task_identity.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/upload_sessions.py"
  - "services/api/src/ge_api/services/repo_imports.py"
  - "cli/src/ge_cli/_push.py"
related:
  - "okf/architectures/task-orgs.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1735"
---

An authenticated contributor can upload a task whose `[task].name` is a single name.
An upload session or packed upload uses the caller's user ID as the org.
A GitHub import uses the connected repository source's owner ID.
The uploader's own user-ID org is created automatically on first publish (whether the
name is bare or explicitly written as `<user_id>/name`), so a first upload works with no
prior setup. Publishing a new, non-fork task under any other explicit `org/name` requires
an existing task org created under Settings, Task orgs (`POST /orgs`); an org with no row
is refused, for admins too, and upload sessions (`POST /uploads`) check new task names
before any file is sent (deferring existing-task permission checks to finalize so
identical-byte retries match `POST /bundles`). New versions of an existing task (even in
an older unclaimed org) and forks kept in an unclaimed parent org continue to work without
an `orgs` row.

Apply the prefix to the captured `task.toml` before parsing the stored version and
computing its Harbor digest. The resulting CAS manifest supplies the declaration for
hosted runs and downloads. A retry uses the same prepared identity.
For `se push --trust`, the local Harbor gate reads a qualified copy of the checked
pack. The pusher's files and the repository commit retain their original spelling.
