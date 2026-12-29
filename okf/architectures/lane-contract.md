---
type: architecture
title: "Lane Contract: What an Execution Lane Must Do"
description: "The rule every execution lane follows (the control plane launches and watches, a machine the lane starts runs Harbor and ships its files to GCS), where GCP Batch implements each part, and why the EC2 lane failed it."
resource: "packages/ge-core/src/ge_core/lanes.py"
tags: [lanes, execution, architecture]
timestamp: "2026-12-22"
status: stable
sources:
  - resource: "packages/ge-core/src/ge_core/lanes.py"
  - resource: "packages/ge-core/tests/test_lanes.py"
  - resource: "packages/ge-core/src/ge_core/ports/runner_state.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/operator_exec.py"
verified:
  by: "claude/control-plane-host-state"
  at: "2026-10-05T20:28:01Z"
  details: "New note (2026-10-05): the lane rule from CLAUDE.md Production rule 2, the eight parts of the contract with the GCP Batch code that does each, what the retired EC2 lane did instead, and the open design questions for a replacement."
  method: "Read against lanes.py (LaneSpec, QueueScope, LANES), ports/runner_state.py (HandleStore), ports/runner.py (PhaseTreeSource), gcp_batch/runner.py (run_phase and its module docstring), gcp_batch/manifest.py (PhaseManifest, SecretPayload, done.json), gcp_batch/credentials.py (impersonation), adapters/gcp_batch_runner.py (read_typed_handle, phase_tree, reconcile), images/batch-runner/Dockerfile (the bootstrap entrypoint), ge_worker/schedules.py (remote-lane-reconcile) and deployment_switches.py; test_production_allows_no_lane_that_runs_on_the_control_plane passes."
  status: pass
stale_after: "2027-04-05"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/aws-ec2-lane.md"
  - "okf/architectures/run-submission.md"
  - "okf/runbooks/main-vm.md"
depends_on: []
covers: []
implements: []
supersedes: []
---

# Lane Contract: What an Execution Lane Must Do

Read this before designing a lane. A lane is one way to run a trial: `docker`, `gke` and
`gcpbatch` today. The rule, from `CLAUDE.md` Production rule 2:

> The control plane only launches and watches a lane. Harbor runs on a machine the lane
> starts, that machine ships each phase's files to GCS, and no lane runs or stores a trial
> on the control-plane host.

The control plane is the hosted API and worker. It keeps no files of its own: files are in
GCS and rows are in Cloud SQL ([main VM runbook](../runbooks/main-vm.md), "Host state").
A lane that runs Harbor inside the worker puts a trial's process, its handle and its
output tree on the worker's disk, so such a lane is for a laptop or a build box only.

The [nested KVM pilot](../adrs/adr-0118-nested-vm-pilot.md) is an operator
experiment outside lane scheduling. It sends a synthetic guest record to a
separate Batch grader through CAS.

## What decides it: the lane's row

Each lane is one `LaneSpec` row in `ge_core/lanes.py`. `queue_scope` says where its job
activities may run:

| `queue_scope` | Meaning | Lanes |
|---|---|---|
| `HOST` | Harbor, the handle file and the output tree are on the worker's own disk | `docker`, `gke` |
| `SHARED` | any worker can reach the provider; nothing is on the worker | `gcpbatch` |

Production allows only `SHARED` lanes. `test_production_allows_no_lane_that_runs_on_the_control_plane`
reads production's `GE_RUNNER__ALLOWED_LANES` value from `deployment_switches.py` and fails,
naming the lane, if one of them is a `HOST` lane. The hosted worker also polls no host
queue (`GE_WORKER_SERVES=["shared","control","imports"]`), so a host-lane job would never start
there, and the API refuses to store one (`RunnerSettings.lane_refusal`). A `shared` lane's `job_terminalize`
runs apart from its workflows on the finish queue (`finish_queue_for`); a `host` lane's stays on its
host's queue, because only that host's disk holds the run tree.

## The contract, and where GCP Batch does each part

| A lane must | GCP Batch |
|---|---|
| Have a row | `LaneSpec(GCPBATCH, SHARED, uses_vm=True, ships_phase_output=True, runner_module=...)` |
| Start its runner through the common bootstrap | the runner image's entrypoint is `runner_bootstrap.py ge_core.gcp_batch.runner` (`images/batch-runner/Dockerfile`); the lane's `runner_module` names the module |
| Read its inputs from the content store by digest | `run_phase` reads a `PhaseManifest` and materialises the task from the CAS on the VM |
| Ship each phase's files and a completion marker | `run_phase` ships the job folder as one CAS tree and writes `jobs/<job_id>/<phase>/done.json`; a phase that ends without it is an infrastructure failure |
| Keep its handle as a database row | `GcpBatchRunner` saves through `HandleStore` (`runner_handles`) before each provider call and reads it nowhere else |
| Let results be read from what it shipped | `GcpBatchRunner.phase_tree` implements `PhaseTreeSource`: ingest reads the shipped manifests, and nothing is extracted on the worker |
| Use credentials that are keyless and never on the worker's disk | the worker impersonates the Batch worker account (`gcp_batch/credentials.py`); a phase's role credentials travel as a `SecretPayload` in Secret Manager |
| Clean up what it started | `GcpBatchRunner.reconcile`, run by the worker's `remote-lane-reconcile` sweep, finds provider jobs with no live row |

For a GCP Batch job identity canary, the VM's keyless account is saved in the
job handle and has object access scoped to that job's managed folder. The VM
still ships its files directly. See [ADR-0036](../adrs/adr-0036-gcp-batch-job-write-isolation.md).

On the Batch VM, agent and grader phases subscribe to local receipt and runtime
changes before launching their owned supervisor. Its exit, Stop, and token renewal
failure also wake the phase; token retirement is attempted first, and unlink
errors propagate. Local cancellation watches the same state until a receipt or
its six-second deadline. A lost native watch retries the subscription with
failure backoff and rechecks after rearming. If a supervisor has exited while a
recorded runtime remains, kernel group liveness is sampled until it disappears.
A cancellation caused by watcher failure is reported as a phase failure; user Stop
and an already-completed result retain their own outcomes.
An unexpired launch intent retains its one-shot deadline if the wall clock moves back.
If a runtime handoff shares that wake, the phase still observes the new group until exit.
Existing receipt and process-identity authority is unchanged; adopted processes
and other provider lanes have separate completion paths.

A Harbor checks job (2026-11-11) needs nothing more from a lane than a run does: the press admits it
on the lane through the same `resolve_sandbox` a fresh run uses (2026-11-12), so a Batch job carries
its project, region and image mappings. Its config carries a
`ge_harbor_checks` key that the supervisor removes before Harbor reads it; after Harbor exits,
the supervisor runs the analyze, check and lint steps on the same machine with the agent's
credential from the channel on stdin and the pick's agent kwargs, plus the channel's own kwargs
(a gateway route's base URL), in `--agent-kwargs`, then writes the exit code. On a gateway route
the runner checks the `ge_harbor_checks` entry against the frozen channel (`_gateway_delivery`),
since nop and oracle name no model. That credential goes to the
steps alone: Harbor's nop and oracle entries get no agent channel, since the oracle runs the
task author's own solution and could send a presser's token out of the sandbox. The run reads as running until
then, so the shipped tree holds `harbor-checks.json`. The steps run in a session of their own,
and under a durable runtime record (the docker lane's) the supervisor first hands that record to
them, so the worker sees their spend as live and a cancel during analyze or check reaches them.
The steps take that stop as `harbor run` does, so the running Harbor job removes its containers,
and a stop they do not honor ends in SIGKILL after the supervisor's kill grace. A cancel that
lands while the tail is starting is held until the handle exists, and the supervisor then stops
the tail's group before it waits. A tail that cannot start is logged and the
exit code is still written, so the run ends and its analyze, check and lint lines read as not run. Any lane whose runner starts the common
supervisor gets this, gcpbatch's VM and the docker lane's worker host alike.

## Harbor's usage reports are off on every lane (2026-12-24)

Harbor posts usage events to its makers unless `HARBOR_TELEMETRY` says off. Importing
`ge_cli_core` sets it to `0` where it is unset or empty (`harbor_telemetry_env`), and processes
started from there inherit it. The docker lane's supervisor, which the Batch VM runs too,
imports it before it starts Harbor and the checks tail; its environment is an allowlist
(`LocalHarborRunner._child_env`) that copies the variable from neither the worker's shell nor a
job. `se`'s gate (`bootstrap_env`) and the team operator's `docker create` build an environment
from nothing and add the function's value, so a non-empty value the `se` user set stays, as
would one set on the runner for the team operator. Nothing in this repo sets one on a lane host.

The full design of that lane is in [Two-VM GCP Batch](two-vm-gcp-batch.md).

## What the EC2 lane did instead

The EC2 lane ([tombstone](aws-ec2-lane.md), retired 2026-10-05) started one EC2 machine per
trial, but Harbor ran inside the worker on the control-plane VM and drove that machine over
SSH. Its row was `HOST` with `uses_vm=True`. So the trial's process, its handle and its whole
output tree were on the control plane's data disk, it shipped no phase output, and it needed
an SSH client and an AWS session on the worker.

## A replacement lane: open questions

The unbuilt design that puts the runner on the machine, as GCP Batch does, is in the
principal's notes (`2026-10-03-ec2-runner-model-plan.md`). It leaves these open:

- The machine image: install Docker at boot (slower start, nothing to maintain) or keep a
  prepared image (faster, one more artifact to keep current).
- How a machine outside GCP reads and writes the GCS content store and pulls from Artifact
  Registry without a key: workload identity federation from the machine's own identity, or a
  short-lived token handed over with the manifest.
- A provider whose sandbox Harbor drives over an API (a hosted sandbox service, for example)
  still needs a runner host that is not the control plane: something must run Harbor, hold
  the output tree while a phase runs, and ship it. The contract above applies to that host.
- The claim cap: the worker's claim loop gives every registered remote lane the
  concurrent-VM ceiling (`JobService` in `services/worker/src/ge_worker/service.py`), which
  is right while GCP Batch is the only one. A lane whose running job holds no VM needs its
  own cap, decided with its row.

A new lane costs one `LaneSpec` row, a runner module the bootstrap can start, its
registration in `build_services` (`packages/ge-core/src/ge_core/adapters/factory.py`), an
`ExecutionLane` row for the API's readiness and image policy
(`services/api/src/ge_api/services/run_group_lanes.py`), and its settings.

## Compute usage metering (2026-10-18)

`LaneSpec.meters_compute` marks every shared VM lane as metered. `test_every_metered_lane_runner_reports_its_launches` fails when a metered lane's runner lacks `RunnerLaunchMetering`; the worker refuses nothing at launch, binding a meter only to a runner that has the port (`compute-usage-metering.md`).

## Hosted team execution

A hosted team launched since 2026-12-23 is an ordinary job on either lane
([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)). The rest of this section covers a job
that stored an operator contract.

The [hosted team operator](two-vm-gcp-batch.md#hosted-team-operator)
uses the Batch VM's existing supervisor and phase receipts. A trusted
runtime must supply a separate operator binding for `team-harness`.
The worker puts the binding in the job secret. A configured Batch lane
runs one trial per VM with an isolated verifier. A later regrade runs the
verifier alone on the selected evidence. The default local Docker runner refuses a
typed hosted team descriptor or seat grants. Neither path changes how
Bespoke teams or sequential roles run.

## Multi-sandbox team runs (2026-12-07, STA-571)

Multi-agent team runs (`team-agent`) reuse the existing `gcpbatch` shared lane (`QueueScope.SHARED`) through `LocalHarborRunner`, with zero control-plane host state (pinned `bespokelabs-sandbox` and `multi-agent-harness` sources are staged via `ge-team-toolchain.pth` alongside `/opt/ge/hub-runtime.tar` in the `batch-runner` image for `gcpbatch`; running locally on the `docker` dev lane requires those packages installed in the local Python environment). `LocalHarborRunner._render_config` selects `ge_core.harbor.team_environment:GeTeamEnvironment`, which registers `ge-docker` (`ge_core.harbor.ge_docker_backend`, subclassing upstream `DockerClient`/`DockerSession`) inside the Harbor subprocess and delegates unmodified to upstream `multi_agent_harness.harbor.environment:TeamEnvironment` with `backend="ge-docker"`, `hub_size_at="start"`, and `n_concurrent_trials=1`. On `gcpbatch`, team jobs run single-phase (`graded_in_place=True`, `at_once=1`, `waves == trials`) so the shared verifier grades the hub's repo and board state in place. The `ge-docker` backend isolates every container inside its own pre-staged egress-sidecar network namespace with per-agent `--internal` hub links and blocking `docker exec` with no polling (upstream `multi-agent-harness` retains its own in-VM timers unmodified per principal ruling 2026-12-07).

`role-relay` adds ordered roles to the team runner. Its task-owned prompts and
folder assignments are data, and its Git hook is installed only in that trial's
hub. The `gcpbatch` team job still uses one VM. When a team task declares a separate
verifier, Harbor restores the declared artifacts into a separate container on
that VM and grades there.
