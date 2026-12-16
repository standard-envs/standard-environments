---
type: adr
title: "ADR-0057: Sequential team roles use a bundled strategy"
description: "GE runs a task's ordered team roles through a bundled, data-driven Harbor orchestration strategy."
tags: [adr, harbor, team-runner]
timestamp: "2026-12-13"
status: stable
related:
  - "okf/architectures/lane-contract.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/two-vm-gcp-batch.md"
links:
  - "https://linear.app/standard-environments/issue/STA-893"
---

# ADR-0057: Sequential team roles use a bundled strategy

## Decision

A team launch selects the GE-owned `role-relay` strategy by name. A task supplies
ordered roles, prompt files, writable folders, durations, a verdict and fix
rounds in `team/team.json`. GE loads the strategy from its own installed package.
The runner sends each role its own prompt, and the roles exchange plans and
feedback on the existing team board. `team/` stays on the runner: a role's
sandbox gets main, which the hub seeds from Harbor's `environment/` upload.

The checker verdict counts only from the top level of a complete JSON object,
and only as a JSON string or `true`/`false`. A missing file, invalid or
unfinished JSON (NaN and Infinity included), JSON nested too deeply to read, a
number anywhere in the file with an exponent too large to read, a missing key,
or a number, null, array or object at the key is recorded as missing and does
not pass, so a fix round runs when one is left. Other numbers elsewhere in the
file are read as decimals, so their size does not matter.
Before each checker run the runner removes the verdict file from the
checker's checkout, so only a verdict that run writes counts. That removal
fails the step under the same symlink and mount check as the clears below.

Before a role starts, the runner clears its workdir and declared hide paths in
that sandbox. It first checks the whole set. A path that is a symlink or is
reached through one, or that equals, contains or sits inside a non-root mount from the sandbox's
mount table or a harness seat folder, fails the step before anything is
cleared. The check covers special files such as FIFOs and sockets. It compares
paths with the mount table using Linux's octal escapes for spaces, tabs,
newlines and backslashes. Hide paths are checked again after the clone, which
can check out a committed symlink.

The trial hub accepts fast-forward Git pushes to main within each role's
declared folders. The harness's team repository already refuses
non-fast-forward pushes and deletions, and GE's hook runs the harness hook
first. The hook checks both the resulting tree and the new commits. A role's
identity may push only from its launch until the runner collects its folders.
When a role's CLI ends or is stopped, the runner first kills every process in
its sandbox whose parent chain reaches the sandbox's PID 1. It reads each
parent from `/proc/<pid>/status`, which escapes a newline the role may put in a
process name. It spares PID 1, its own processes and any command in a live
exec, whose chain ends outside the sandbox. The role's launch command has
returned by then, and the cleanup holds the harness's checkpoint lock, so no
checkpoint job is running there. The runner then commits on main from the hub.
Git checks a push's old value of main when the push lands, so that commit
refuses every push the role sent before it, and none can land while the
folders are collected. For both refresh and collection the runner starts with
a fresh Git directory and disables system and global Git settings. It supplies
the credential store path from the harness. The GE Docker backend exposes the
hub without extra HTTP headers, so the runner skips the seat's Git include.
The runner then empties the push policy and
commits on main again, which refuses any push admitted during the collect. A role's
pushes therefore reach main only during its own turn, and after the final
checker's folders are collected no identity can push. A role that runs as root
in its sandbox can change what later commands there run, such as a binary or
`/etc/ld.so.preload`, so a process it starts can outlive its phase; that
process can push only as the same role, during that role's later turns. A
role's pushed tree is data: the runner reads it through Git, and clears a path
from it in a sandbox only after the symlink and mount check above.
Harbor exports that tree and runs the task's grader using its selected verifier
mode. A separate verifier runs in a separate container on the team's Batch VM.

## Alternatives considered

Loading a Python strategy from the task bundle would run dataset code on the
runner host. Keeping the strategy in GE leaves datasets in control of role data
and keeps the existing named strategies on their upstream execution path.
