---
type: architecture
title: "AWS EC2 Lane (retired)"
description: "Retired 2026-10-05: the Harbor EC2 lane, its AWS estate and its settings are gone; this tombstone says why it was retired and what a replacement must do differently."
resource: "packages/ge-core/src/ge_core/lanes.py"
tags: [aws, ec2, retired]
timestamp: "2026-10-05T17:39:01Z"
status: deprecated
sources:
  - resource: "packages/ge-core/src/ge_core/lanes.py"
  - resource: "packages/ge-core/tests/test_lanes.py"
  - resource: "packages/ge-core/tests/test_storage_removal_guard.py"
  - resource: "packages/ge-core/src/ge_core/harbor_plugin_shim.py"
  - resource: "services/api/src/ge_api/services/sandbox.py"
  - resource: "services/api/src/ge_api/services/run_group_lanes.py"
verified:
  by: "claude/retire-ec2-lane"
  at: "2026-10-05T18:50:33Z"
  details: "IAM Credentials API kept (2026-10-05, PR 723 review): the registry-puller bullet says the API moved into the Batch root's own list. Earlier: Retired (2026-10-05): the note is a tombstone; every module, test, Terraform root and setting it described is deleted in the same change."
  method: "IAM Credentials API kept (2026-10-05): read against infra/gcpbatch/main.tf (local.apis and the moved block) and worker_impersonators; terraform test in infra/gcpbatch failed tests/worker_identity.tftest.hcl before the list entry and passes after (3 passed). Earlier: Retired (2026-10-05): read against lanes.py (no ec2 row), config.py (no RunnerEnvironment.EC2, no Ec2Settings, retired_lane_refusal), run_group_lanes.py (no ec2 ExecutionLane), jobs.grading_source_refusal and round_completion._source_job; checked that git grep -i ec2 over packages/ge-core/src, services/*/src and cli/src finds only the retired_lane_refusal docstring in config.py and a digest in dataset_admission.py, that test_the_retired_ec2_lane_is_no_runner_environment, test_a_stored_retired_lane_is_refused_by_name_on_every_deployment, test_a_historical_ec2_source_is_refused_as_a_retired_lane, test_an_agent_retry_of_a_historical_ec2_job_is_refused_by_name and test_completion_refuses_a_round_only_a_retired_lane_produced pass, and that prod held three ec2 jobs, all failed, none unfinished (read-only query, 2026-10-05)."
  status: pass
stale_after: "2027-04-05"
related:
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/architectures/aws-batch.md"
  - "okf/adrs/adr-0011-main-vm-hosting.md"
depends_on: []
covers:
  - "infra/aws-ec2/**"
  - "infra/gcpbatch/registry_puller.tf"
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
implements: []
supersedes:
  - "okf/architectures/aws-batch.md"
---

# AWS EC2 lane (retired)

Retired on 2026-10-05. The lane ran each trial on its own EC2 VM through Harbor's
`EC2Environment`, but Harbor itself ran inside the worker on the control-plane VM and
drove each trial VM over SSH. That put a trial's process, its handle and its whole output
tree on the control plane's data disk, and the lane shipped no phase output to GCS. The
control plane is meant to keep no files or rows of its own. Files live in GCS and rows in
Cloud SQL. The lane was live for three days and ran three production jobs, all of which
failed.

What went with it:

- The `ec2` runner environment, its lane row, `Ec2Settings` (`GE_EC2__*`),
  `ec2_lane.json`, the runner (`adapters/ec2_lane.py`), the Harbor environment subclass
  (`harbor/ec2_environment.py`), the keyless AWS session (`aws_federation.py`) and the
  session probe the Harbor plugin shim called.
- EC2 admission in `services/api/src/ge_api/services/sandbox.py`, the lane's row and SSH
  readiness probe in `run_group_lanes.py`, and the worker's launch-cap branches for a
  host lane that holds a VM.
- `infra/aws-ec2/` (security group, IAM role and policy, account IMDSv2 defaults) and the
  `ge-registry-puller` service account with its grants (`infra/gcpbatch/registry_puller.tf`,
  the main VM's token-creator binding). Nothing else minted a registry token for a VM
  outside GCP. That file also enabled the IAM Credentials API, which the keyless Batch
  worker's impersonation calls, so `infra/gcpbatch/main.tf` now lists it with the root's
  other APIs and a `moved` block keeps the state entry.
- `openssh-client` in the control-plane image, and `ec2` in production's
  `GE_RUNNER__ALLOWED_LANES`, which is `["gcpbatch"]` again.
- The `boto3` pin (with `botocore`, `s3transfer` and `jmespath` in `uv.lock`). No AWS lane
  is left, and the removal guard now forbids the SDK in every project file
  (`test_storage_removal_guard.py`). This change edits `ge_core/config.py`, which is in
  the runner recipe's import closure, so the runner contract moves and the first launch
  after the deploy starts one demand-driven runner build (`RunnerImageWorkflow`); dropping
  the pin in the same change costs no second build.

What stays:

- The `harbor-patches` pin still carries Harbor's own `EC2Environment`; nothing here
  imports it.
- The main VM's fixed egress address. It replaced Cloud NAT and is the VM's only way out.
- Old rows. `job_submissions.environment` is plain text, so the three `ec2` jobs still list
  and open. Their output files lived only on the VM's disk. A retry, a regrade or a round
  completion that would launch on the lane is refused by name. `retired_lane_refusal` in
  `ge_core/config.py` answers "the ec2 lane is retired: no worker runs it" for any stored
  lane that is no longer a `RunnerEnvironment`. `RunnerSettings.lane_refusal`, the regrade
  check and round completion all ask it, on every deployment.

A replacement lane follows the [lane contract](lane-contract.md): the control plane
launches and polls, a machine the lane starts runs Harbor, and each phase ships its files to
GCS, as [two-VM GCP Batch](two-vm-gcp-batch.md) does. The unbuilt runner-on-the-VM design
for EC2 is in the principal's notes (`2026-10-03-ec2-runner-model-plan.md`).
