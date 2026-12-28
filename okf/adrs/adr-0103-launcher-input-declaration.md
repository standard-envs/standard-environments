---
type: adr
title: "ADR-0103: Store launcher input declarations on task versions (withdrawn)"
description: "Withdrawn 2026-12-27: no task version ever stored a declaration; its empty column is dropped."
resource: "services/api/src/ge_api/db/tables/tasks.py"
tags: [adr, teams, storage]
status: deprecated
timestamp: "2026-12-26"
sources:
  - "services/api/src/ge_api/db/tables/tasks.py"
covers:
  - "services/api/migrations/versions/20261226_task_launcher_input_declaration.py"
  - "services/api/migrations/versions/20261228_drop_launcher_input_declaration.py"
related:
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
  - "okf/adrs/adr-0105-register-authored-launcher-inputs.md"
  - "okf/architectures/content-addressed-storage.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1736"
  - "https://linear.app/standard-environments/issue/STA-1687"
  - "https://linear.app/standard-environments/issue/STA-1683"
---

# ADR-0103: Store launcher input declarations on task versions (withdrawn)

Withdrawn on 2026-12-27 (STA-1736). No task version ever stored a declaration and no job
ever carried one. A package's picks reach it through the member rows of `task/task.toml`,
which the machine edits in the run's own copy before `start.sh` starts
([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)). A package that keeps a second
roster file reads those rows itself.

It reserved the nullable `tasks.launcher_input_declaration` column. Migration `b7e15c9d2a64`
drops it, after release `r20261228-0650` put the code that no longer maps it in production:
Migrate runs before Deploy, and code that still maps a dropped column cannot insert a task.
