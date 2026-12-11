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
depends_on:
  - "okf/architectures/content-addressed-storage.md"
implements:
  - "okf/adrs/adr-0028-task-archive-downloads.md"
---

# Task bundle downloads

`GET /tasks/{task_id}/archive` downloads the bundle of a published task version. Each UUID
addresses the same version throughout its lifetime, including superseded versions. The API
requires an authenticated caller. It applies the existing task visibility predicate for owned,
listed, benchmark, organization, and shared rows, including returned forks and administrator
access. Absent and invisible IDs both return 404 before any storage access. An indexed task
without an available archive returns 409. A transient error that prevents opening the archive
returns the API's retryable storage 503.

After copying the archive digest the route releases its database connection and checks the
CAS object type. A legacy gzip tar uses the object's stored size and verified reader to return
the original bytes. The last chunk is held until the reader verifies EOF. For a layered bundle
the API verifies the manifest digest and canonical entries first. It streams a PAX tar with
root-relative paths, directory entries and regular files with the recorded 0644 or 0755 mode.
Tar ownership and timestamps are zeroed. Each blob is read at its manifest size through its
verified EOF. The framing and gzip compression are shared with the trial run-folder download.
The trial service still owns the scrubber, omission notes, and size policy.

The response uses `application/gzip`, `Content-Disposition: attachment` with a
`task-<uuid>.tar.gz` filename, and `Cache-Control: private, no-store`. Between requests
CAS holds the manifest or legacy tar and the addressed blobs. If storage fails after headers,
the body terminates early and the active reader closes. A client must complete the download
and verify the gzip trailer before publishing an extracted checkout.
