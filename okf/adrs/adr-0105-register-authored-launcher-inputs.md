---
type: adr
title: "ADR-0105: Register authored launcher inputs on import (withdrawn)"
description: "Withdrawn 2026-12-27: import no longer reads `[[metadata.launcher_inputs]]`, which no package used."
resource: "services/api/src/ge_api/services/bundles.py"
tags: [adr, harbor, teams, authoring]
status: deprecated
timestamp: "2026-12-27"
sources:
  - "services/api/src/ge_api/services/bundles.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0103-launcher-input-declaration.md"
  - "okf/adrs/adr-0104-read-declared-launcher-inputs.md"
  - "okf/architectures/repo-imports.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1736"
  - "https://linear.app/standard-environments/issue/STA-1710"
---

# ADR-0105: Register authored launcher inputs on import (withdrawn)

Withdrawn on 2026-12-27 (STA-1736). No task version ever stored a declaration and no job
ever carried one. A package's picks reach it through the member rows of `task/task.toml`,
which the machine edits in the run's own copy before `start.sh` starts
([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)). A package that keeps a second
roster file reads those rows itself.

It had an import read `[[metadata.launcher_inputs]]` from `task.toml` and store the mapping.
That table is now ordinary metadata with no effect.
