---
type: architecture
title: "Task bundle downloads"
description: "Authorization and CAS streaming for complete task archives."
resource: "services/api/src/ge_api/services/task_archive.py"
tags:
  - architecture
  - tasks
  - storage
timestamp: "2026-12-11T00:00:00Z"
status: stable
sources:
  - "okf/adrs/adr-0028-task-archive-downloads.md"
  - "packages/ge-core/src/ge_core/ports/storage.py"
covers:
  - "packages/ge-core/src/ge_core/tar_stream.py"
  - "services/api/src/ge_api/routers/tasks.py"
  - "services/api/src/ge_api/services/task_archive.py"
  - "services/api/tests/test_task_archive.py"
  - "cli/src/ge_cli/_task_archive.py"
  - "cli/src/ge_cli/_task_io.py"
  - "cli/tests/test_cli_task_archive.py"
  - "cli/tests/test_task_io.py"
  - "cli/src/ge_cli/_eval.py"
  - "cli/tests/test_eval_cli.py"
depends_on:
  - "okf/architectures/content-addressed-storage.md"
implements:
  - "okf/adrs/adr-0028-task-archive-downloads.md"
---

# Task bundle downloads

`GET /tasks/{task_id}/archive` downloads the bundle of a published task version. Each UUID
addresses the same version throughout its lifetime, including superseded versions. The API
requires an authenticated caller. It applies the existing task visibility predicate for owned,
listed, benchmark, organization, and shared rows, including owner-published forks, returned forks and administrator
access. Absent and invisible IDs both return 404 before any storage access. Before streaming,
the route returns 409 for an indexed task with a missing or invalid archive and 503 if storage
is temporarily unreachable.

Task detail's legacy `bundle_url` field always returns null. The archive route first authorizes
the task and resolves the caller's launch organization. In a build that registers the
[prepaid gate](../adrs/adr-0046-prepaid-launch-gate.md), an enrolled prepaid organization with
no available credit receives HTTP 402. The API copies the checked organization and archive digest,
releases the database connection and checks the CAS object type. A legacy gzip tar uses the
object's stored size and verified reader to return the original bytes. The last chunk is
held until the reader verifies EOF. For a layered bundle the API first verifies the manifest
digest and canonical entries. It streams a PAX tar with
root-relative paths, directory entries and regular files with the recorded 0644 or 0755 mode.
Tar ownership and timestamps are zeroed. Each blob is read at its manifest size through its
verified EOF. The framing and gzip compression are shared with the trial run-folder download.
The trial service still owns the scrubber, omission notes, and size policy.

The response uses `application/gzip`, `Content-Disposition: attachment` with a
`task-<uuid>.tar.gz` filename, and `Cache-Control: private, no-store`. Between requests
CAS holds the manifest or legacy tar and the addressed blobs. A storage or integrity failure
after HTTP 200 headers terminates the body early and closes the active reader. Both OpenAPI
and the Task format guide tell clients to complete the download and verify the gzip trailer.
The transfer meter records delivered body bytes as `task_pull`, including bytes sent before
an interrupted response, under the organization used for the credit check.

## CLI client

The standalone-PyPI CLI modules (`cli/src/ge_cli/_task_io.py` and
`cli/src/ge_cli/_task_archive.py`, zero `ge_core`/`harbor`/`google`/`ge_api` imports) expose
discovery and archive checkout using the stored `se auth` API key:

- **`se task ls`**: requests one page from `GET /tasks` (`visible` default, `mine` resolves
  `user_id` via `GET /identity/current` into `contributor_id`, `benchmark` sets
  `visibility=benchmark`), forwards `--query`/`--limit`/`--offset`, and validates required response
  keys before rendering or emitting `--json`.
- **`se task pull <ref> [destination] [--version N]`**: resolves either a UUID (refusing
  `--version`) or `org/name` via `GET /tasks/{org}/{name}/versions`, reads `GET /tasks/{task_id}`,
  validates any derived default destination leaf through the single component validator with strict
  Windows/POSIX rules (refusing drive prefixes such as `C:foo`, colons, reserved device names,
  trailing spaces/periods, control characters, and `.git`/`.hg`/`.svn`), and checks for an
  occupied destination (including dangling symlinks) before downloading the archive. For
  another author's task, it prints a fork command for the exact version and the task page link.
- **`se task fork <ref> [destination] [--version N]`** checks an explicit destination
  before creating a private copy through `POST /forks`. It reports the new version's UUID
  before downloading that version with the same extractor. If the checkout fails, the
  recovery command pulls the existing fork. [ADR-0031](../adrs/adr-0031-cli-task-fork-roundtrip.md)
- **Prepaid credit**. If an archive request returns HTTP 402, ask an organization owner
  to add credit in Settings → Usage, then retry the pull.
- **Staging and extraction refusals**: downloads `GET /tasks/{task_id}/archive` with
  `Accept-Encoding: identity` (`follow_redirects=False`) into a private staging dir, drains and
  verifies the complete gzip stream, rejects symlinks, hardlinks, FIFOs, devices, `.git`/`.hg`/`.svn`
  dirs, traversal/absolute/backslash/drive/control paths, duplicate or Unicode NFC/casefold
  collisions, root `task.toml` `[task].name` mismatches, and (when `os.name == "nt"`)
  Windows-forbidden characters `: < > | " ? *`, trailing spaces/periods, and reserved device names.
  Portable modes (`0755`/`0644`) are restored and failed pulls remove staging and any newly created
  empty parent dirs before atomic no-clobber publish.

`se eval pull <section> <id> [destination] [--revision REV]` reuses that extractor for a saved
eval artifact. It reads `GET /refinement/eval-artifacts/{section}/{id}`, refuses a `--revision`
that is not the manifest's current revision, then streams
`GET /refinement/eval-artifacts/{section}/{id}/archive?revision=<current>`. The section is one of
`eval-plans`, `edd`, `state-packs`, `eval-builds` or `state-items`. The id must match `^[a-z0-9][a-z0-9._-]*$`
(`_artifact_id` in `cli/src/ge_cli/_eval.py` checks before any request), so a dot is allowed after the
first character and `a..b` is accepted. Earlier versions also refused any id containing `..` and any
id over 96 characters; the CLI now applies no length limit.
After extraction it requires the archive's top-level `artifact.json` (or `state-pack.json` for a
state pack) to name the same id and revision, and the remaining files to equal the manifest's
`files` table (plus `scenario_files` for a state pack) in path, size, SHA-256 and mode (`0755`
where the entry says `executable`, else `0644`). A mismatch, an undeclared entry or a dropped
transfer removes the staging directory and publishes nothing. `se eval ls [--section]` lists
`GET /refinement/eval-artifacts`. Neither command runs anything it downloads.
