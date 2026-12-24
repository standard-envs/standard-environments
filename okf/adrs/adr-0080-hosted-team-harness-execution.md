---
type: adr
title: "ADR-0080: Freeze one hosted team attempt per Batch VM"
description: "Bind a complete lineup to a task version and an operator contract before Harbor starts the trial."
resource: "packages/ge-core/src/ge_core/harbor/team_contract.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-22"
sources:
  - "packages/ge-core/src/ge_core/harbor/team_contract.py"
  - "packages/ge-core/src/ge_core/ports/runner.py"
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "packages/ge-core/tests/test_team_contract.py"
  - "packages/ge-core/src/ge_core/gcp_batch/shape.py"
  - "packages/ge-core/tests/test_gcp_batch_team_shape.py"
  - "packages/ge-core/src/ge_core/gcp_batch/handle.py"
  - "packages/ge-core/src/ge_core/gcp_batch/manifest.py"
  - "packages/ge-core/src/ge_core/gcp_batch/runner.py"
  - "packages/ge-core/src/ge_core/gcp_batch/operator_exec.py"
  - "packages/ge-core/src/ge_core/adapters/local_runner.py"
  - "packages/ge-core/src/ge_core/runner_images.py"
  - "packages/ge-core/tests/test_gcp_batch_operator_exec.py"
  - "packages/ge-core/tests/test_gcp_batch_team_wire.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "packages/ge-core/src/ge_core/harbor/image_sources.py"
  - "packages/ge-core/src/ge_core/harbor/source_approval.py"
  - "packages/ge-core/src/ge_core/harbor/image_build.py"
  - "packages/ge-core/tests/test_hosted_team_images.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/tests/test_hosted_team_image_admission.py"
related:
  - "okf/adrs/adr-0062-public-core-private-hosted-boundary.md"
  - "okf/adrs/adr-0063-team-evaluations.md"
  - "okf/adrs/adr-0073-committed-team-packages.md"
  - "okf/architectures/lane-contract.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1072"
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0080: Freeze one hosted team attempt per Batch VM

[ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md) replaces this record for every new launch (2026-12-23). What follows
covers the jobs that stored a contract before it.

[STA-1072](https://linear.app/standard-environments/issue/STA-1072) assigns
each task, lineup and round in [STA-1070](https://linear.app/standard-environments/issue/STA-1070)
one Harbor trial on its own Batch VM. The team lead can leave members idle.
Provision the complete roster so that a later message can still start a seat.

## Contract

The operator supplies an opaque contract UUID, the task digest and the package
fingerprint from the stored version. Version 1 uses the package stamp's hex
value and the usual `sha256:` prefix for digests. The package binds the plugin
files and local launcher. The host must never run that launcher or import task
code. A seat command is data for its sandbox.

`team_execution_contracts` checks the authored workflow before applying
selections. It accepts the workflow metadata, plugins, members, contact
rules and stop conditions defined in `team_contract.py`. Extra fields,
including host hooks, image overrides and mounts, are rejected. `terminal` is
accepted, but the contract does not carry it: it is for a team that runs as
[one ordinary task](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#a-task-that-brings-its-own-terminals). The CLI
planner resolves the runtime for each unique member name. A credential
choice alone preserves the command. A catalog replacement drops the old
command. Scripted seats remain in the roster.

`LineupPlan` hashes the effective runtimes and seat selections. The judge
stays outside the lineup. The contract also binds the operator and package
identity, each seat's startup rule, role, prompt and plugin list, the
`can_message` and `ends_when` rules, the build recipe and verifier isolation.
An omitted sender keeps the workflow default. An explicit empty recipient
list grants no contacts. Senders, recipients and stop conditions must name
roster members.

Both digests use compact JSON with sorted keys. A trusted caller keeps the
descriptor independently. `TeamExecutionContract.verify` parses the contract
and compares the public fields and the digest of the normalized contract
with that descriptor. A digest supplied by the task cannot authorize execution.

## Hosted execution

The shared lane starts the VM and Harbor owns execution and grading there.
Size the VM for the hub, separate member containers, service replicas and
verification. Build `environment/Dockerfile` once from the selected version's
`environment` directory for `linux/amd64`. Give the hub and every member the
same local image. Keep it on that VM and discard it at teardown.

Under [ADR-0062](adr-0062-public-core-private-hosted-boundary.md), the
operator supplies a separate private OCI image pinned by digest. Keep its
implementation outside public wheels, the ordinary runner image and the
task build context. Resolve the approved operator revision independently
of task metadata. Keep each seat's credentials separate from the judge's.

Use message delivery, readiness, exit and cancellation events to advance
the trial. Starting a deferred member must preserve its unread messages.
Use one-shot deadlines for expiry. Stop writers and seal the evidence
before Harbor grades in an isolated verifier container on the same VM.
Tear down attempt resources on completion, failure or cancellation. A retry
uses the same frozen inputs with fresh state.

## Source approval for one attempt

The descriptor's `task_digest` identifies the stored archive. The API and
VM compare it with the selected archive digest and check the package stamp
in `task.toml` against `package_fingerprint`. A different archive needs a
new descriptor even when the Dockerfiles and image pins stay the same.

Use the version's [source approvals](../architectures/source-image-approval.md)
for both roles. The selected Dockerfile stage and its base stages must
support the hosted `linux/amd64` target. The verifier must have its own
recipe or image and cannot depend on the task image. Hosted image
preparation selects the `tests` role and rejects separate step verifiers.
Keep verifier-only dependencies out of the task
build policy. The [image preparation helper](../architectures/two-vm-gcp-batch.md#hosted-team-image-preparation)
returns the local Docker image ID for the hub and members and keeps the
verifier pins separate.

## Capacity for one attempt

Derive the public seat count from the frozen roster. The operator can also
bind numeric resource requests to the contract. Each phase lists its own
concurrent services, replica counts and storage, including files retained
from earlier phases. The contract digest covers these requests. The lineup
digest still identifies the effective roster and its selections.

Use [one sizing calculation](../architectures/two-vm-gcp-batch.md#hosted-team-sizing)
for preflight and Batch placement. Fit the peak of each resource independently.
The VM must hold the declared workload even when the host reserve will not fit.
Keep setup, play, seal and isolated verification on one deadline.

## Batch wire format

Use a [versioned agent manifest and handle](../architectures/two-vm-gcp-batch.md#hosted-team-wire-format)
for the public descriptor. An older worker ignores unknown handle fields.
Giving hosted attempts their own handle version makes that worker refuse
the handle before it can overwrite the descriptor. Keep existing versions
and serialized bytes for ordinary jobs, sequential steps and Bespoke teams.

Bind the private seat grants to the job UUID and contract digest. The
trusted runner receives them through the job secret. The independent
judge keeps its own credential and gateway fields. A separate regrade
receives neither the execution descriptor nor the participant grants.

Grants bound to a roster instead of a contract belong to
[a team that runs as an ordinary task](../architectures/two-vm-gcp-batch.md#a-team-as-an-ordinary-task).
Such a job has no descriptor and no operator, and this record's rules do not cover it.

## Implementation boundary

The public interface defines the data and its validation. `JobSpec.team_execution`
carries the typed descriptor and disappears from serialized jobs when unset.
The predicate recognizes typed contracts and descriptors. Neither a task tag
nor a Harbor agent name establishes operator approval. Existing Bespoke
`team-agent` routing is unchanged. The worker accepts an explicit descriptor for
sizing and [seat credentials](adr-0082-team-credentials.md#worker-launch).
A grader-only retry uses the source lineup to identify a team when its
Harbor config omits the agents.

For STA-1072, configure the same `GE_GCPBATCH__TEAM_OPERATOR` JSON object
on the API and worker. Set `contract_id` to the installed revision's UUID
and `image` to its canonical registry digest. Set `agent`, `environment`
and `verifier` to trusted Harbor import paths in `module:Class` form. Assign
a new UUID whenever the image or entry points change. The deployment owns
these values. Tasks cannot supply them.

This object no longer turns team launches on ([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)),
and the API freezes no new descriptor. A job launched before that has one, built
from the selected lineup, package stamp and admitted archive.
Beside it, the job's Harbor config keeps the installed `agent`, `environment`
and `verifier` paths, without the image, so its trials' setup
[can be read](../architectures/run-outcome-classification.md#hosted-team-harness-evidence-rubric-revisions-and-withheld-grades)
after the operator changes.
The worker reconstructs the roster for sizing and launch and checks it
against the descriptor and installed revision before activating seats.

The phase secret binds the resolved runner and operator pins to a digest
of the public manifest. The VM reconstructs `TeamOperatorBinding` and checks
the runner reference, phase, private grants and operator configuration
before accessing the CAS. A regrade binds the chosen archive and retained
source through its own manifest. It receives the judge without seats.

The VM [supervises the attached operator](../architectures/two-vm-gcp-batch.md#hosted-team-operator)
through a dedicated `LocalHarborRunner`. Keep the operator image, Docker
socket and role files out of task and verifier containers. The trusted
operator owns that isolation and the private Harbor integration.
It builds the verifier on the VM's Docker daemon, so the VM first stages the
approved verifier images there. The operator image does not contain `ge_core`,
so `request.json` carries the judge CLI pins and update switches it applies, and
`seats.json` carries each seat's [agent entry](adr-0082-team-credentials.md#each-seats-agent-entry).
