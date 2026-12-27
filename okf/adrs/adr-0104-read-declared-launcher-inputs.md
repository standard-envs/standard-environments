---
type: adr
title: "ADR-0104: Read declared launcher inputs by member name (withdrawn)"
description: "Withdrawn 2026-12-27: the reader and renderer for a package's second roster file are removed, since nothing used them."
resource: "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
tags: [adr, harbor, evaluations, teams]
status: deprecated
timestamp: "2026-12-26"
sources:
  - "packages/ge-core/src/ge_core/gcp_batch/start_sh.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1736"
  - "https://linear.app/standard-environments/issue/STA-1691"
  - "https://linear.app/standard-environments/issue/STA-1700"
  - "https://linear.app/standard-environments/issue/STA-1684"
---

# ADR-0104: Read declared launcher inputs by member name (withdrawn)

Withdrawn on 2026-12-27 (STA-1736). No task version ever stored a declaration and no job
ever carried one. A package's picks reach it through the member rows of `task/task.toml`,
which the machine edits in the run's own copy before `start.sh` starts
([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)). A package that keeps a second
roster file reads those rows itself.

It described a reader and renderer for JSON and TOML roster files outside `task.toml`.
