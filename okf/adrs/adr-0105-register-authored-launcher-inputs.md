---
type: adr
title: "ADR-0105: Register authored launcher inputs on import"
description: "CLI push and GitHub import bind an optional task.toml mapping to a new team package version."
resource: "services/api/src/ge_api/services/bundles.py"
tags: [adr, harbor, teams, authoring]
status: stable
timestamp: "2026-12-27"
sources:
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/task_runtime.py"
  - "services/api/src/ge_api/services/repo_imports.py"
  - "services/api/src/ge_api/services/upload_sessions.py"
  - "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
covers:
  - "services/api/tests/test_bundle_launcher_inputs.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0103-launcher-input-declaration.md"
  - "okf/adrs/adr-0104-read-declared-launcher-inputs.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1710"
---

# ADR-0105: Register authored launcher inputs on import

An author can commit the mapping between the team declared in task.toml and the
configuration files its launcher reads. The same declaration supports JSON maps
and nested TOML lists.

During direct import from a stored layer manifest, bundle indexing recognizes
`[[metadata.launcher_inputs]]` when the root task.toml has a nonempty team roster
and the archive holds `team/launcher/start.sh` as a file. Each entry uses the paths,
mirrors and named roster locations defined in [ADR-0104](adr-0104-read-declared-launcher-inputs.md).
Use the archived layout. For example, a file alongside the package's start.sh
has an archive path under `team/launcher/`.

When a fresh version is indexed, the platform supplies the new task UUID and the
row's final archive digest. The shared declaration model validates the authored
list. A valid mapping is saved in the existing private task column in the import
transaction. An absent or invalid mapping leaves it empty. The import reads the
mapping from task.toml and leaves checking the referenced files and members to
resolution. Credentials belong in the existing launch credential path.

The indexer skips this registration for fork-line versions, catalog publications and
reused digests. A reused version keeps its archive and any previous declaration.
Registration alone grants no execution permission and enables no launch options.
