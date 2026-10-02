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
timestamp: "2026-10-02T05:20:02Z"
status: draft
sources:
  - "infra/aws-ec2/main.tf"
  - "infra/aws-ec2/outputs.tf"
  - "infra/aws-ec2/versions.tf"
  - "infra/aws-ec2/tests/ec2.tftest.hcl"
  - "cli/tests/test_aws_ec2_estate.py"
  - "packages/ge-core/src/ge_core/ec2_lane.json"
verified:
  by: "claude/u4-aws-ec2-infra"
  at: "2026-10-02T05:20:02Z"
  method: "Codex round (2026-10-02): read against infra/aws-ec2/main.tf (local.lane from ec2_lane.json; LaunchOnlyBoundedVolumes, LaunchOnlyTaggedLaneSizes, TerminateOnlyLaneInstances), outputs.tf managed_tag; terraform test 2 passed; test_the_lane_tag_and_bounds_come_from_the_shared_file red then green. Earlier: U4 (2026-10-02): read against infra/aws-ec2/*.tf; terraform test 2 passed with mock providers; cli/tests/test_aws_ec2_estate.py 2 passed; the default VPC (vpc-0e46b83c82a71766b) was created with aws ec2 create-default-vpc and a RunInstances/TerminateInstances round trip into it is recorded under .notes/plans/probes/2026-10-02-ec2-lane/."
  details: "Codex round (2026-10-02): the worker policy's tag, instance types and volume cap come from ge_core/ec2_lane.json; managed_tag is an output."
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
---

# AWS EC2 Lane

The lane runs each trial on its own EC2 VM through Harbor's `EC2Environment`, driven by
the worker on the main VM over SSH. Only free definitions persist in AWS, so nothing
bills while no trial runs. Lane code (settings, runner, reaper) follows in the next PR;
this note covers the estate it needs.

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
