---
type: adr
title: "ADR-0028 Task archive downloads"
description: "Read a complete immutable task archive through the authorized task API."
resource: "services/api/src/ge_api/services/task_archive.py"
tags:
  - adr
  - tasks
  - storage
timestamp: "2026-12-11T00:00:00Z"
status: stable
sources:
  - "services/api/src/ge_api/routers/tasks.py"
  - "services/api/src/ge_api/services/task_archive.py"
  - "cli/src/ge_cli/_task_io.py"
  - "cli/src/ge_cli/_task_archive.py"
depends_on:
  - "okf/adrs/adr-0002-content-addressed-task-store.md"
  - "okf/adrs/adr-0030-cli-pypi-packaging.md"
links:
  - "https://linear.app/standard-environments/issue/STA-775"
  - "https://linear.app/standard-environments/issue/STA-782"
  - "https://linear.app/standard-environments/issue/STA-958"
---

# ADR-0028 Task archive downloads

## Status

Accepted for [STA-775](https://linear.app/standard-environments/issue/STA-775).

## Context

A task version addresses either a layered manifest or a historical gzip tar in CAS. A signed URL
to a layered manifest gives the caller an index of files. A checkout needs every member's bytes,
including binary files and executable scripts.

## Decision

Serve `GET /tasks/{task_id}/archive` on the authenticated API. The UUID pins one immutable version
and task-detail visibility grants access to its archive. Task detail retains the nullable
`bundle_url` field and always returns null. Clients download through the API archive.

[STA-958](https://linear.app/standard-environments/issue/STA-958) checks the caller's prepaid
launch organization after authorization. It returns HTTP 402 if the enrolled prepaid organization
has no available credit. Release the database connection after copying the digest and checked
organization. Meter the successful response body as `task_pull` under that organization.
[ADR-0048](adr-0048-per-user-transfer-metering.md)

Relay a legacy gzip tar through a verified CAS reader. For layers, verify and decode the manifest
and stream each verified blob into a root-relative PAX tar with its stored portable file mode.
Generate gzip for the request from existing CAS objects. This avoids a second stored archive or
a checkout on the API host.

## Consequences

The layered manifest digest identifies the stored manifest. Verification of the download covers the
manifest and its members in CAS, as well as gzip completion in the client. A blob failure after
headers interrupts the body. Clients can stage downloads and publish the checkout once the gzip
stream and extraction have completed. The standalone CLI exposes task listing (`se task ls`) and
safe archive checkout (`se task pull`) over this endpoint without monorepo imports, enforcing
member-path validation, root `task.toml` identity checks, and atomic no-clobber publish.
[Task bundle downloads](../architectures/task-bundle-downloads.md)
