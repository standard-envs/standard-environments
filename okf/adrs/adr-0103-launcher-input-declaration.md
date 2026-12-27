---
type: adr
title: "ADR-0103: Store launcher input declarations on task versions"
description: "Reserve an optional platform-owned declaration for a task version and its exact archive."
resource: "services/api/src/ge_api/db/tables/tasks.py"
tags: [adr, teams, storage]
status: stable
timestamp: "2026-12-26"
sources:
  - "services/api/src/ge_api/db/tables/tasks.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/review.py"
  - "services/api/src/ge_api/services/fork_updates.py"
  - "services/api/src/ge_api/services/bundle_restore.py"
covers:
  - "services/api/migrations/versions/20261226_task_launcher_input_declaration.py"
  - "services/api/tests/test_launcher_input_declaration.py"
related:
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
  - "okf/adrs/adr-0105-register-authored-launcher-inputs.md"
  - "okf/architectures/content-addressed-storage.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1687"
  - "https://linear.app/standard-environments/issue/STA-1683"
---

# ADR-0103: Store launcher input declarations on task versions

A package launcher may read its roster from files outside the inputs hashed by Harbor.
The archive address can change on the same task UUID and Harbor digest during a legacy
archive restore or a fork update. A declaration must identify the archive it describes.

Store the platform's optional declaration in `tasks.launcher_input_declaration`,
a nullable JSONB column. The task row supplies the version identity, and the declaration
carries the exact `archive_digest`. SQL NULL represents absence. Task-authored review
metadata has its own ingest path and can be replaced when the same digest is indexed again.

Ordinary ORM task reads defer this column. Task list and detail responses, public benchmark
documents and Zero publications omit it. Versions created by draft sealing or fork creation
leave the column empty.
[ADR-0105](adr-0105-register-authored-launcher-inputs.md) describes when direct bundle import
sets it on a fresh version. [ADR-0106](adr-0106-register-existing-launcher-inputs.md)
covers contributor registration on an existing version.

Before a consumer uses a declaration, it must match the current task version and archive
address. Credentials belong in the existing launch credential path.
