# Skill refinement for Task QA

This GE-native plugin proposes changes to existing skills from retained execution
evidence. Task QA owns the conversation, immutable baseline, candidate revisions,
evaluation links, feedback and private activation. The plugin generates a proposal;
it cannot approve or activate one.

The design draws on the standalone `trace-to-skill` application's trajectory-to-rule
workflow. This package is a new implementation using GE's plugin runner, shared
Postgres database and CAS. It does not run the standalone server, copy its database,
or replace an imported skill with a fixed document template.

## Use

1. Configure **Skill refinement** in Settings → Plugins with a supported harness,
   model and credential.
2. In Task QA, attach completed runs or analysis reports, then open **Refine a skill**.
3. Select a registered plugin's declared instruction files or a complete skill
   overlay previously uploaded through the run launcher. State the desired change.
4. Prepare the snapshot, then launch refinement. Inspect the candidate's diff,
   evidence excerpts, counterexamples and evaluation notes.
5. Choose a private evaluation benchmark and review the baseline/candidate launch.
   Both arms use exact skill overlays with the same model, judge, effort and lane.
6. Inspect the evaluation results, record feedback and activate privately or reject.
   Rollback restores the previous active revision, or the shipped default.

Analysis skills use the separately authored analysis evaluation tasks. Benchmark
agent skills, including code review, use the corresponding benchmark evaluations.
The plugin does not author or alter either evaluator. Harbor replaces the complete
named skill folder, so evaluation inputs and trusted checkers must live outside
that folder. Analyst tasks pass their stable input path through `--recorded`.

## Contract

`inputs/packet.json` contains exact editable baseline text and digests, source IDs,
a file inventory and human feedback. Inventory entries name each file and digest;
empty `text` means content was not preloaded, and `omitted_bytes` records its size.
The agent selects full staged files to read. Citation excerpts load on demand.
Full source artifacts are staged beside the packet, along with the complete
baseline bundle and any prior candidate.
Benchmark executions, analyst executions and analysis reports have
separate source kinds. Analyst evidence keeps ATIF in place of each paired native log,
and a report with no retained traces stages without them.

The output is `candidate.json` plus `SUMMARY.md`, or a summary explaining why no
candidate is supported. Each changed file names its base
digest and cites packet sources for its rationale and expected effect. The API
validates these against the retained packet and preserves every unchanged file,
including executable assets. Prose changes cannot replace the trusted final check.

Refinement is private and admin-only. Plugin adoption applies to
new executions by that user, pinned to the installed plugin version. Benchmark
adoption is an explicit choice in that user's benchmark run launcher; null overlay
continues to mean image skills.
Already queued work retains its original revision. Plugin updates use the shipped bundle until a compatible revision is prepared.
Public entry points and automatic promotion are not supported.

[Live acceptance](ACCEPTANCE.md) records the exercised workflow and remaining gates.

Version `0.6.0` renames the plugin from `trace-to-skill` to `skill-refinement`, freeing
that name for the trace-to-skill feature (STA-172). A data migration moves its settings,
personal picks and run history to the new name; queued `0.5.0` executions must be launched again.

Version `0.3.0` adds each selected execution's grader files under `task-graders/`, never
its `solution/`. ATIF replaces paired native logs for benchmark trials and analysts alike,
and a selected analysis with no retained traces no longer refuses a refinement. Queued
`0.2.1` executions and private overrides targeting it cannot run as this revision.

Version `0.2.1` reads frozen QA discussion alongside the existing objective and evidence.
Human corrections remain requirements; prior assistant suggestions remain hypotheses.

Version `0.2.0` introduces inventory-only evidence packets. Queued `0.1.0` executions
and private overrides targeting that version cannot run as the new plugin revision.
