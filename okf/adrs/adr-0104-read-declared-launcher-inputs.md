---
type: adr
title: "ADR-0104: Read declared launcher inputs by member name"
description: "Resolve selected fields and prepare private JSON and TOML copies for an exact task version."
resource: "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-26"
sources:
  - "packages/ge-core/src/ge_core/harbor/launcher_inputs.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "packages/ge-cli-core/src/ge_cli_core/harbor/safe_read.py"
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
  - "packages/ge-core/src/ge_core/harbor/launch_option_types.py"
covers:
  - "packages/ge-core/tests/test_launcher_inputs.py"
  - "packages/ge-core/tests/test_launcher_input_writer.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1691"
  - "https://linear.app/standard-environments/issue/STA-1700"
  - "https://linear.app/standard-environments/issue/STA-1684"
---

# ADR-0104: Read declared launcher inputs by member name

A launcher can read a second roster alongside the one in `task.toml`. Use an external
declaration bound to the task UUID and exact archive address to describe these inputs.
The reader accepts a verified archive directory or an already fetched manifest view.

An input declares one JSON or TOML archive file, its exact mirrors and one or more
roster locations. Each location names literal table keys and maps a platform member
to an exact map key or a unique name in a list. A root map and a nested worker list
can share a file. The ordinary team in `task.toml` supplies the platform member names
and uses its single team members list. Within a file, each roster location is unique
and each declared member binds to one row. A declared field cannot replace another
row or the keys used to reach a roster. A declared mirror is a second archive file
with the same bytes and format. A launcher that stages its own copy can omit an
absent mirror.

The reader resolves `cli`, `model` and `reasoning`, plus typed options when the caller
supplies existing registry descriptors for the selected harness. It returns the exact
locations of requested fields and records whether each value is present. A field declared
in both the ordinary and native inputs has a separate result for each file. Value presence
distinguishes absent values from null, false and zero. Missing or ambiguous selected rows,
unreadable inputs, unequal mirrors and unbound or ill-typed fields fail the selection as a whole.
Archive or version mismatch fails before file reads. A request with no selected fields
returns an empty result. A selection without a declaration returns no native binding.

A shared renderer accepts a verified archive directory or prefetched manifest
view and returns changed bytes by archive-relative file name, including mirrors.
The preparation helper renders one copy in archive layout in the caller's private
directory. The caller supplies admitted values and registry descriptors for the
selected harness. The renderer checks the
types of selected values and applies them at the resolved locations. The authored
command and omitted fields keep their values. An admitted null for `reasoning`
removes that key wherever it is present, including a JSON key with a null value.
An absent key stays absent. Other selected fields require values of their declared
types. Selected false and zero keep their types. Each declared mirror gets the same
bytes as its source and keeps its own mode. JSON rewrites preserve existing number
spellings. TOML edits preserve unrelated text. A launcher with a generated mirror
can stage it from the updated source.

The helper places the completed copy at `private/content` for restoration. An empty
selection leaves the copied files untouched.

Package submission accepts optional `start_sh.selected_fields` by member.
Each name selects a field of that member's catalog target. An explicit choice
can match the ordinary default while changing a second roster. Neither a login
alone nor an unmarked target requests an edit to the second roster.

For marked choices the shared resolver reads the version's private declaration.
It checks the native files with the same renderer used for the VM copy. A stale
native declaration, missing binding or unequal mirror fails the selection.
Without native sources the ordinary writer still handles CLI, model and effort.
Additional registered options require native bindings. The group keeps the field
names for Run again and hashes the frozen selection in the execution snapshot.

For Batch package launches, the agent phase can carry the selected task UUID,
the declaration for native files, member values and their registered option types.
The runner checks the declaration against that UUID and the phase archive digest
when it resolves the selected fields. The existing member writer handles changes
to `task.toml` separately. The caller still supplies the admitted selection.
Confirm that the package reads the changed files before offering a setting.

For a grading retry that needs the original task digest, use the same renderer
on the pinned manifest with the source job's saved option types and selections.
Replay the edits before restoring package paths so that a mirror inside the task
contributes to its digest under the usual Harbor rules. A launcher-only file
stays outside that digest. Rebuilding the digest does not execute the launcher.
