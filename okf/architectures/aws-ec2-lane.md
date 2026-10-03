---
type: architecture
title: "AWS EC2 Lane"
description: "The AWS estate behind the Harbor EC2 lane: the default VPC, one SSH-only security group admitting the main VM's /32, account IMDSv2 defaults, and a keyless worker role the main VM's service account assumes with a Google identity token."
resource: "infra/aws-ec2/main.tf"
tags:
  - architecture
  - aws
  - ec2
  - terraform
  - identity
timestamp: "2026-10-03T14:45:46Z"
status: draft
sources:
  - "infra/aws-ec2/main.tf"
  - "infra/aws-ec2/outputs.tf"
  - "infra/aws-ec2/versions.tf"
  - "infra/aws-ec2/tests/ec2.tftest.hcl"
  - "cli/tests/test_aws_ec2_estate.py"
  - "packages/ge-core/src/ge_core/ec2_lane.json"
  - "packages/ge-core/src/ge_core/adapters/ec2_lane.py"
  - "packages/ge-core/src/ge_core/harbor/ec2_environment.py"
  - "packages/ge-core/src/ge_core/aws_federation.py"
  - "packages/ge-core/src/ge_core/ec2_session_probe.py"
  - "packages/ge-core/src/ge_core/harbor_plugin_shim.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
verified:
  by: "claude/local-docker-public-digests"
  at: "2026-10-03T14:45:46Z"
  method: "Local Docker public digests (2026-10-02): admission paragraph read against sandbox._require_stageable (ec2 keeps require_registry_digest for pinned refs, new lane-naming refusal) and test_a_pinned_public_image_is_refused_on_ec2_naming_the_mirror. Earlier: Read against sandbox._ec2_sandbox and task_runtime.compose_built_services; test_an_ec2_task_whose_dockerfile_harbor_builds_from_a_recorded_base_runs and test_an_ec2_task_with_a_compose_build_service_is_still_refused red then green; 97 passed. Earlier: Read against sandbox._ec2_sandbox (refusal removed, note at the code; base still frozen by _docker_images_from) and task_runtime (harbor_built_images deleted); test_an_ec2_task_whose_dockerfile_harbor_builds_from_a_recorded_base_runs red then green; prod task ffdb0051's tests/Dockerfile is the fixture shape. Earlier: Codex round 10 (2026-10-02): read against Ec2Lane.terminate_job_instances (instance_terminated waiter, 5 s x 60); test_a_jobs_leftover_vms_are_terminated_before_it_launches_again red then green. Earlier: Codex round 9 (2026-10-02): read against GeEc2Environment._stream_tar/_download_dir_from_host/_download_file_from_host (overrides Harbor's, called from its compose ops), Ec2Settings.max_artifact_mib and Ec2Lane.environment_kwargs; test_an_artifact_directory_streams_to_disk_and_extracts and test_an_artifact_over_the_cap_is_refused_before_it_lands red then green; ge-core + cli 3900 passed. Earlier: Codex round 8 (2026-10-02): read against Ec2Lane.terminate_job_instances and Ec2HarborRunner._submit_sync; test_a_jobs_leftover_vms_are_terminated_before_it_launches_again and test_the_ec2_runner_clears_orphans_before_harbor_launches red then green. Earlier: Codex round 7 (2026-10-02): read against task_runtime.harbor_built_images and sandbox._ec2_sandbox; test_an_ec2_task_whose_dockerfile_harbor_builds_is_refused red then green; services/api/tests 4425 passed. Earlier: Codex round 6 (2026-10-02): read against run_group_lanes.remote_lane_reasons (lane_providers guard) and routers/jobs.py (VM_LANES and ZERO_COST_NATIVE_AGENTS refusal); test_a_single_job_on_a_lane_without_readiness_is_accepted and test_a_zero_cost_agent_cannot_fan_out_attempts red then green; services/api/tests 4424 passed. Earlier: Codex round 5 (2026-10-02): read against sandbox._ec2_sandbox (_admission_sources refusal before image freezing); test_an_ec2_task_built_from_source_is_refused red then green. Earlier: Codex round 4 (2026-10-02): read against ge_worker.service admission (host_remote/shared_remote by WORKER_LOCAL_ENVIRONMENTS), sandbox.resolve_run_group_sandboxes EC2 branch (gather return_exceptions), jobs.stored_sandbox_kwargs and _incompatible_active_fields; test_a_nondefault_host_lane_shares_the_host_job_ceiling, test_a_refused_ec2_task_waits_out_its_siblings and test_an_active_ec2_replay_returns_the_same_job red then green. Earlier: Codex round 3 (2026-10-02): read against run_group_lanes.remote_lane_reasons (both routers), ExecutionLane.per_task_kwargs and routers/run_groups._resolve_sandboxes, sandbox.resolve_run_group_sandboxes EC2 branch (semaphore + catalog lock), _ec2_reasons/_ec2_admission single flight; each finding's test red then green. Earlier: Codex round 2 (2026-10-02): read against config.Ec2Settings._within_the_role_policy (whole rows), ec2_environment._before_compose (tag only when local != remote), routers/run_groups._preflight_lane (readiness for every non-Docker lane), worker service.admit (local_holds_vm caps); each finding's test red then green. Earlier: Codex round (2026-10-02): read against jobs.sandbox_columns, tables/jobs.py environment_kwargs, sandbox.resolve_sandbox/_ec2_sandbox, ec2_lane (_ami_id, Ec2HarborRunner._render_config, host_external_ip note, ssh_admission_reasons client_config), ec2_environment (_before_compose/_login/_logout), aws_federation (bounded_config, session sts_config), config.Ec2Settings._within_the_role_policy, ec2_lane.json ami_owner (probe describe-images.json OwnerId 099720109477); each finding's test red then green. Earlier: Restack (2026-10-02): read against config.py (EC2_LANE, Ec2Settings defaults), adapters/ec2_lane.py (MANAGED_TAG, MANAGED_VALUE) and infra/aws-ec2/main.tf (local.lane: LaunchOnlyTaggedLaneSizes, LaunchOnlyBoundedVolumes, TerminateOnlyLaneInstances); test_the_lane_tag_sizes_and_disk_cap_come_from_the_shared_file red then green; #617's terraform test 2 passed. Earlier: EC2 lane layer 2 (2026-10-02): read against ec2_lane.py, ec2_environment.py, aws_federation.py, ec2_session_probe.py, harbor_plugin_shim.py (_agent_session_state), evidence.py (_SUPPORTED_ENVIRONMENT_TYPES), sandbox._ec2_sandbox and run_group_lanes._ec2_reasons; test_ec2_lane.py 16, test_ec2_environment.py 7, test_sandbox_ec2.py 7 and test_harbor_ec2_attestation.py green (the attestation tests failed before the shim change). Earlier: U4 (2026-10-02): read against infra/aws-ec2/*.tf; terraform test 2 passed with mock providers; cli/tests/test_aws_ec2_estate.py 2 passed; the default VPC (vpc-0e46b83c82a71766b) was created with aws ec2 create-default-vpc and a RunInstances/TerminateInstances round trip into it is recorded under .notes/plans/probes/2026-10-02-ec2-lane/."
  details: "Local Docker public digests (2026-10-02): the admission paragraph says ec2 keeps central-only pins while the docker lane takes public ones. Earlier: EC2 admits role Dockerfiles Harbor builds from a frozen base; Compose build: services stay refused (review finding, 2026-10-02)."
  status: pass
stale_after: "2027-04-02"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/gcp-control-plane.md"
  - "okf/adrs/adr-0011-main-vm-hosting.md"
depends_on:
  - "okf/adrs/adr-0011-main-vm-hosting.md"
implements: []
supersedes:
  - "okf/architectures/aws-batch.md"
covers:
  - "infra/aws-ec2/**"
  - "packages/ge-core/src/ge_core/ec2_lane.json"
  - "cli/tests/test_aws_ec2_estate.py"
  - "packages/ge-core/src/ge_core/adapters/ec2_lane.py"
  - "packages/ge-core/src/ge_core/harbor/ec2_environment.py"
  - "packages/ge-core/src/ge_core/aws_federation.py"
  - "packages/ge-core/src/ge_core/ec2_session_probe.py"
  - "packages/ge-core/tests/test_ec2_*.py"
  - "packages/ge-core/tests/data/ec2/**"
  - "services/api/tests/test_sandbox_ec2.py"
  - "services/worker/tests/test_harbor_ec2_attestation.py"
---

# AWS EC2 Lane

The lane runs each trial on its own EC2 VM through Harbor's `EC2Environment`, driven by
the worker on the main VM over SSH. Only free definitions persist in AWS, so nothing
bills while no trial runs. Status stays draft until the first live acceptance run.

## Estate (`infra/aws-ec2`)

| Resource | Why |
|---|---|
| `aws_default_vpc` | AWS-managed VPC, internet gateway and public subnet per zone in `us-east-2`, all free. Harbor passes no subnet, so AWS picks the zone. |
| `aws_security_group.trial` | One ingress rule: TCP 22 from the main VM's reserved egress /32 (`main_vm_egress_ip`, ADR-0011). Egress is open for registry pulls and model APIs. |
| `aws_ec2_instance_metadata_defaults` | Account-wide IMDSv2 with hop limit 1; no instance profile is attached. |
| `aws_iam_role.worker` + policy | `ge-ec2-worker`, assumed with `AssumeRoleWithWebIdentity` by the main VM's runtime service account. |

There is no subnet, NAT, EIP, route table, S3, ECR, Secrets Manager, Batch or instance
profile; `cli/tests/test_aws_ec2_estate.py` refuses any other AWS resource type and any
backend but GCS (`aws-ec2` prefix in the shared tfstate bucket).

## Keyless worker identity

The trust policy has three `StringEquals` conditions on Google's token claims:
`accounts.google.com:aud` (`azp` when set), `:oaud` (the real `aud`) and `:sub`, all
equal to the runtime account's unique id. The worker requests its identity token with
that id as the audience, so every claim matches whether or not Google sets `azp`, and a
token the account mints for any other audience is refused. The role's policy allows:

- `RunInstances` only into `ge-ec2-trial`, only for instances tagged `ge:managed=ec2` at one
  of the lane's sizes, and with no volume above its disk cap. The tag, the sizes and the cap
  live once, in `packages/ge-core/src/ge_core/ec2_lane.json`, which Terraform reads with
  `file()`, so a stolen worker session buys nothing the lane would not launch.
- `CreateTags` only at launch.
- `TerminateInstances` only on `ge:managed=ec2` instances.
- Read-only describes, and `ssm:GetParameter` on the Ubuntu 24.04 AMI parameter.

The egress address and the service account are read from control-plane
state (`terraform_remote_state`), not restated here.

## Lane code

- **Row and settings.** `RunnerEnvironment.EC2` with a `LaneSpec` of `HOST`, `uses_vm=True`,
  `ships_phase_output=False`. Harbor and the output tree live on the worker, which counts
  each job against the VM ceiling and ingests results as for Docker. `Ec2Settings`
  (`GE_EC2__*`) carries the four estate outputs, the AMI parameter, a VM lifetime cap
  (360 minutes), the disk cap and the `instance_types` rows (m7i-flex, 2 to 32 vCPUs, read
  from `DescribeInstanceTypes`). Rows, cap, the `ge:managed` tag and the AMI owner come
  from `ec2_lane.json`, the file the IAM policy is bounded by, so the next size is one row
  there. An override may narrow the rows or the cap, never widen them, and each row must
  match the file whole (a known name cannot claim more vCPUs or memory than it has):
  `Ec2Settings` refuses anything else at load.
- **Admission** (`sandbox._ec2_sandbox`). Images are frozen to central-registry digests
  through the Docker lane's `_docker_images_from`, but a pinned image must be a central
  pin here (`_require_stageable`; the docker lane also takes public pins, 2026-10-02), and
  the refusal names this lane and the mirror. The task's size comes from `task_resources`, with disk sized by the recorded
  image bytes (frozen digests size by identity, so a task with no id yet is sized too), and
  the smallest row that holds it is frozen as `machine_type`, with the disk as `disk_gb`.
  Those are the job row's `sandbox_machine_type` and `sandbox_disk_gib` columns
  (`jobs.sandbox_columns`), which `JobSubmission.environment_kwargs` hands back to the
  worker for a row with no GCP estate. A task no row holds, or one asking for more disk
  than `GE_EC2__MAX_DISK_GIB` (500), is refused at submit, as is a legacy tarball bundle
  and a source-built task image: Harbor would build it on the VM, whose group allows all
  egress, so its `build_network` could not be enforced (gcpbatch runs those). A role
  Dockerfile with no `docker_image` (every apex task's `tests/Dockerfile`) is admitted and
  built on the VM: its `FROM` base is frozen to a registry digest like any image, and its
  `RUN` steps reach no network the task's own `test.sh` lacks in that container. A Compose
  service with `build:` is still refused (`task_runtime.compose_built_services`), since no
  freeze reads a build context and its base would be unpinned.
  `GE_RUNNER__ENVIRONMENT=ec2` with no selection is admitted the same way. A replay
  of a live job compares the sandbox as the row stores it (`stored_sandbox_kwargs`), and a
  single job with a zero-cost agent (`nop`) on a VM lane is refused above `n_attempts=1`,
  since its $0 estimate would leave each extra trial VM unmetered. A group's tasks
  are admitted concurrently (bundle reads bounded by `_ADMISSION_READS`, catalog queries
  in turn on the one session; every task settles before a refusal is raised), and the lane row declares `machine_type` and `disk_gb`
  per-task (`per_task_kwargs`), so a group of differently sized tasks is one plan.
- **Runner.** `Ec2HarborRunner` is `LocalHarborRunner` with an `Ec2Lane` binding.
  - The binding supplies the import path `GeEc2Environment` and each job's kwargs: AMI
    from SSM (refused unless `DescribeImages` shows Canonical, `099720109477`, owns it),
    the frozen size, root volume, the trial group, IMDSv2 hop 1, terminate on shutdown,
    and tags `ge:managed=ec2`, `ge:deployment`, `ge:job_id`.
  - A job runs one trial at a time (`n_concurrent_trials=1`): each trial is its own VM,
    and the worker's `max_concurrent_vms` counts a running job as one. Its Harbor process
    runs on the worker (`QueueScope.HOST`), so its claims also draw on `max_running_jobs`
    whether EC2 is the default lane or registered beside docker.
  - `GeEc2Environment` streams each artifact download (`tar cf -` over SSH) to a file
    beside its target, extracts it with Harbor's `extract_dir_from_file`, then removes it;
    past `GE_EC2__MAX_ARTIFACT_MIB` (4096) the transfer is killed and the trial fails, so a
    large output never sits in the worker's memory (Harbor buffered the whole stream).
  - Before Harbor launches, `Ec2HarborRunner._submit_sync` terminates any live VM tagged
    with the job's id (`Ec2Lane.terminate_job_instances`) and waits for `terminated`, since
    attestation counts `shutting-down` as live; one trial runs at a time, so such
    a VM is an orphan of an attempt a worker restart lost, and the retry must not add a twin.
  - Each job gets a fresh ed25519 key, written 0600 into the job's `secrets/` folder that
    `discard_secrets` already removes. Its public half reaches the VM through cloud-init
    `user_data`, which also schedules `shutdown -h +<lifetime>`.
  - No subnet and no key pair are sent.
  - Frozen images are staged on the VM, never on the worker's daemon.
- **`GeEc2Environment`.** It checks task Compose (`validate_compose_networks`) before any
  AWS call, and opens its EC2 client on the keyless role (`aws_federation.session`, which
  re-assumes it before the hour ends), never through an AWS profile, key file or env var.
  In `_before_compose`, for each frozen digest in turn, it:
  - mints a fresh 30-minute reader-only token by impersonating `ge-registry-puller`
    (one pull may take that long, so a token is never reused);
  - pipes it to `docker login --password-stdin`;
  - pulls the digest, and tags it with the task's local name unless the task names the
    digest itself (a digest is no tag target);
  - logs out, even after a failed pull, and refuses the trial when the logout fails.
- **Reaper.** `Ec2HarborRunner.reconcile` runs in the worker's lane sweep. It describes
  this deployment's live `ge:managed=ec2` instances and terminates those whose job this
  database has finished. An instance whose job id no row explains belongs to another
  database sharing the tag: it is reported, not killed, and its own shutdown timer bounds it.
- **Readiness** (`run_group_lanes._ec2_reasons`). It names unset settings or a missing
  worker, then checks with one `DescribeSecurityGroups` that the trial group admits this
  host's external /32, read from the GCE metadata server (the static address #615 gives
  the main VM). A laptop has no such address, so the lane is refused there. Every AWS call
  in the check carries `aws_federation.bounded_config` (2 s connect and read, one attempt),
  because the 10-second `wait_for` cannot stop its thread, and overlapping polls share the
  one probe in flight (kept only until it finishes). `remote_lane_reasons` runs this
  readiness, like every non-Docker lane's, before a run group or a single job writes a row.
- **Attestation.** The evidence plugin's rotation and the worker's topology gate accept
  `ec2` as well as `docker` (`_SUPPORTED_ENVIRONMENT_TYPES`), still only for a separate
  verifier. Before rotating, the stdlib-only shim runs `python -m ge_core.ec2_session_probe`
  with only `PATH` in its environment. Rotation proceeds only when AWS reports no
  unterminated instance tagged `harbor:session=<trial>__env`. A worker-side `docker ps`
  could never see an EC2 session, so it proves nothing here.
