---
type: adr
title: "ADR-0106: Register launcher inputs for an existing version"
description: "A contributor can bind a roster mapping to an existing package without replacing the archive."
resource: "services/api/src/ge_api/services/launcher_input_registration.py"
tags: [adr, harbor, teams, authoring]
status: stable
timestamp: "2026-12-27"
sources:
  - "services/api/src/ge_api/routers/tasks.py"
  - "services/api/src/ge_api/services/launcher_input_registration.py"
  - "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
covers:
  - "services/api/tests/test_launcher_input_registration.py"
related:
  - "okf/adrs/adr-0103-launcher-input-declaration.md"
  - "okf/adrs/adr-0104-read-declared-launcher-inputs.md"
  - "okf/adrs/adr-0105-register-authored-launcher-inputs.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1683"
---

# ADR-0106: Register launcher inputs for an existing version

[Direct import](adr-0105-register-authored-launcher-inputs.md) preserves a reused
version. For a package that predates the mapping, the contributor can send
`LauncherInputDeclaration` to `PUT /tasks/{task_id}/launcher-inputs`. The path
and body must identify the same visible version and the body must name its
current archive digest.

An identical declaration succeeds without rereading storage. A different
declaration can replace a valid one for the same UUID only after the archive
address changes. An unrecognized record or a record for another UUID stays put.

Before writing, the API releases the database connection and opens the layered
archive. It checks for `team/launcher/start.sh` and uses the
[shared reader](adr-0104-read-declared-launcher-inputs.md) on every declared
member and field, without harness option descriptors. The reader checks row
locations, types of present non-null values and mirror bytes. A field may be
absent. Registration neither runs the launcher nor proves it reads a field.

One conditional update writes the private declaration if the UUID, visibility
predicate, contributor, archive digest and previous value still match.
A lost match returns 409. The request leaves the stored package unchanged.
