---
type: adr
title: "ADR-0073: Keep the launcher with a committed team task"
description: "CLI push and GitHub import select the same files from a launcher package."
resource: "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-21"
sources:
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "packages/ge-core/src/ge_core/repo_tasks.py"
  - "cli/src/ge_cli/_push.py"
  - "cli/src/ge_cli/_task_archive.py"
  - "services/api/src/ge_api/services/repo_imports.py"
  - "services/api/src/ge_api/services/bundles.py"
related:
  - "okf/architectures/repo-imports.md"
  - "okf/adrs/adr-0063-team-evaluations.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1071"
---

# ADR-0073: Keep the launcher with a committed team task

[STA-1071](https://linear.app/standard-environments/issue/STA-1071) needs
one collection manifest. A launcher can prepare a plugin from files already
in the package. Committing its staging output would duplicate that source.

## Decision

Use the existing version and archive for each package. A collection opts in
with `kind = "team-package"`. Select direct children with `start.sh` and
`task/task.toml`. Share the path mapping between the CLI and GitHub.
Keep the Harbor view at the root. Store companions under `team/launcher/`,
including the local overrides listed in `launcher_files`. Restore the layout
on pull. Include launcher content in the version fingerprint.

## Consequences

Imports use committed files and never run setup. The launcher stays local
unless the person who added the version launches it on the run's machine
([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)).
Hosted execution still requires a usable Harbor environment. Ordinary team
collections keep their existing discovery and packaging rules.
