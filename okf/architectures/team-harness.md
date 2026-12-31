---
type: architecture
title: "How a team runs on a VM"
description: "Follow a hosted team from a named lineup through the task image build, CLI setup, grading and retained evidence."
resource: "packages/ge-core/src/ge_core/harbor/team_contract.py"
status: draft
tags: [teams, harbor, gcp-batch]
sources:
  - resource: "web/src/components/team-lineup.tsx"
  - resource: "services/api/src/ge_api/services/team_submission.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/team.py"
  - resource: "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - resource: "packages/ge-core/src/ge_core/harbor/source_environment.py"
  - resource: "packages/ge-core/src/ge_core/harbor/image_build.py"
  - resource: "packages/ge-core/src/ge_core/harbor/team_evidence.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/runner.py"
related:
  - "okf/adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md"
  - "okf/adrs/adr-0098-launch-from-a-packages-start-sh.md"
  - "okf/architectures/task-orgs.md"
  - "okf/architectures/per-task-image-builds.md"
  - "okf/architectures/two-vm-gcp-batch.md"
depends_on: []
covers: []
---

# How a team runs on a VM

A hosted trial gives Harbor one agent, `team-harness`. Its `PlainTeam` class starts the message hub and the members in the task's main container. An eleven-member team can therefore have one job, one trial and eleven member trajectories.

![An on-demand task image is built on the agent VM before the team starts its CLIs. The package launcher has a separate entry point.](../diagrams/team-harness.png)

[Edit the diagram in Excalidraw](../diagrams/team-harness.excalidraw).

## From a selection to a job

1. **Identify the version.** The Runs group displays the stored task organization and name. For a qualified `[task].name` such as `example/review`, the prefix comes from the manifest. Adding that version to a benchmark preserves its identity. The [task organization](task-orgs.md) governs publication. Task visibility, sharing and benchmark grants govern who can read it. The billing organization is separate.
2. **Resolve the members.** The individual form starts a job. The benchmark form submits a run group per selected team task. The lineup uses the names in `[[metadata.team.members]]`. A member may also carry a flat string-to-string `labels` table (such as `rung`) stored on seat rows for grouping without affecting lineup digests. A credential-only choice sends a credential reference for that member. A harness replacement can also specify a model and options. An omitted member keeps its authored configuration. Reordering rows does not move a named override.
3. **Prepare the trial.** The API checks the selected routes and judge. The worker supplies the roster and each model member's launch data. The runner points `TEAM_SEATS_FILE` at a private file containing the roster (with member `labels` stripped for runtime compatibility) and named entries. Each entry can carry the resolved model, options and environment. Treat this file as secret. The [Batch architecture](two-vm-gcp-batch.md#a-team-as-an-ordinary-task) describes login files, gateway and proxy addresses, and the shared network.

## How a Dockerfile build can precede “Skipping install”

The runner image supplies the execution tools. The task image supplies the environment. The CLI is a program that runs inside that environment. Check each step separately.

| Question | Evidence |
| --- | --- |
| Did this task request a build? | Look for `image_policy = "on_demand"` under `[metadata.ge]` and the packaged `environment/Dockerfile` or Compose build context. A recipe can pull a base image. |
| Did the build finish? | For a Dockerfile build, open the trial's `image-build-environment.jsonl`. Look for the recipe's `built` record and image ID. The builder tags the local image and Harbor starts from that tag. A separate verifier can have its own build log. See [per-task image builds](per-task-image-builds.md). |
| Who supplied the CLI? | Read the member's setup line. For a task default, a plugin may install the CLI, the image may supply it, or Harbor may install it. A replacement uses the selected harness's setup. [ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md) describes the launch rules and exceptions. |
| What did Harbor skip? | “Skipping install, using the agent in the image” is the installed agent's setup message. Harbor skips its own install call and still runs configuration. A plugin may already have installed the program during this trial. The message cannot tell you how the task image was built. |
| What did the member actually use? | Compare planned and observed CLI, model and effort by member name. Open its `agent/<member>/trajectory.json` when retained. An outer agent's `options_model` message concerns that class's extra arguments. The named member entries travel in the seat file. |
| Did the member do any work? | Read `activity_state` and `activity_provenance` on its `trial_team_members` row. This launch writes no `usage.json`, so a member that was launched and left no work on record is `unknown`. See [seat use](run-outcome-classification.md#seat-scores-and-seat-use). |

A public network policy explains messages about ignored additional allowlists. Network access and image construction are separate decisions. The verifier may grade in place or in a separate phase. Check the grade and individual criteria even when the job succeeded.

## When the package owns startup

For the person who added a team package, the task page and private benchmarks launch with `start_sh` by default. That launch restores a private copy of the package and invokes its `start.sh` in the runner container. The script controls setup and may start its own services and Harbor. Read its own build and setup evidence. The platform collects the package's jobs directory. [ADR-0098](../adrs/adr-0098-launch-from-a-packages-start-sh.md) explains argument handling and when grading stays with the script.
