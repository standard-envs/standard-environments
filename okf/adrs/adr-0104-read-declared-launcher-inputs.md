---
type: adr
title: "ADR-0104: Read declared launcher inputs by member name"
description: "Resolve selected fields from an exact task version's archived JSON and TOML."
resource: "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-26"
sources:
  - "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/safe_read.py"
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
covers:
  - "packages/ge-core/tests/test_launcher_inputs.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1691"
---

# ADR-0104: Read declared launcher inputs by member name

A launcher can read a second roster alongside the one in `task.toml`. Use an external
declaration bound to the task UUID and exact archive address to describe these inputs.
The reader accepts a verified archive directory or an already fetched manifest view.

Each source names a JSON or TOML file and the literal table keys leading to its roster.
It maps a platform member to an exact map key or to the unique value of the list row's
declared name key. Each member declares its fields. The ordinary team in `task.toml`
supplies the platform names. A declared mirror is a second archive file with the same
bytes and format. A launcher that stages its own copy can omit an absent mirror.

The reader resolves `cli`, `model` and `reasoning`, plus typed options when the caller
supplies existing registry descriptors for the selected harness. It returns the exact
locations of requested fields and records whether each value is present. A field declared
in both the ordinary and native inputs has a separate result for each file. Value presence
distinguishes absent values from null, false and zero. Missing or ambiguous selected rows,
unreadable inputs, unequal mirrors and unbound or ill-typed fields fail the selection as a whole.
Archive or version mismatch fails before file reads. A request with no selected fields
returns an empty result. A selection without a declaration returns no native binding.

The API and VM can call the same reader on their archive views. Registration, preview
and delivery into the disposable copy require separate integration. A successful lookup
establishes the declared paths and stored values. Actual consumption requires evidence
from the package's launcher.
