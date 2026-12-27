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
  - "packages/ge-cli-core/src/ge_cli_core/harbor/safe_read.py"
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "packages/ge-core/src/ge_core/harbor/launch_options.py"
covers:
  - "packages/ge-core/tests/test_launcher_inputs.py"
  - "packages/ge-core/tests/test_launcher_input_writer.py"
related:
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1691"
  - "https://linear.app/standard-environments/issue/STA-1700"
  - "https://linear.app/standard-environments/issue/STA-1683"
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
command stays intact. Omitted fields keep their values except for the fixed tier below. An admitted null for `reasoning`
removes that key wherever it is present, including a JSON key with a null value.
An absent key stays absent. Other selected fields require values of their declared
types. Selected false and zero keep their types. Each declared mirror gets the same
bytes as its source and keeps its own mode. JSON rewrites preserve existing number
spellings. TOML edits preserve unrelated text. A launcher with a generated mirror
can stage it from the updated source.

A model can encode its fixed tier in the same row's declared, nonempty reasoning
string. For a single terminal `-{reasoning}` slot after a literal base and a command
with one `{model}` slot and no `{reasoning}`, use the tier frozen by
[submission](../architectures/run-submission.md#a-launch-from-the-packages-own-startsh-2026-12-24)
for that member and source. Submission checks the saved login's catalog or, on
Task default, the harness's model and effort rules. Replace the selected ID's final tier with the slot
and set the adjacent reasoning to the tier. An explicitly selected effort must agree.
Direct rows keep the full model. A pair of selected fields alone also occurs in
old jobs, so without this record the renderer continues to write the selected values.

The helper places the completed copy at `private/content` for restoration. An empty
selection leaves the copied files untouched. The Batch agent VM uses the helper before
restoration for native declarations and named model and reasoning in `start_sh.launcher_inputs`.
Actual consumption requires evidence from the package's launcher.

Regrade verifies the frozen declaration against the source version and archive. It renders
the prefetched native files, remaps the edits into the restored task and uses Harbor's
file selection to reconstruct the source lock digest.
