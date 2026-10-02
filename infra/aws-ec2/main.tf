# The EC2 lane's AWS estate (plan U4): only free definitions, so nothing bills while
# idle. Harbor launches each trial VM into the default VPC and terminates it.

# The worker's identity and its fixed egress address come from the control plane.
# `main_vm_egress_ip` is the reserved address PR 615 (U8) adds; this module plans only
# once that output is applied, and never falls back to the NAT's changing address.
data "terraform_remote_state" "control_plane" {
  backend = "gcs"
  config = {
    bucket = var.control_plane_state_bucket
    prefix = "control-plane/dev"
  }
}

data "google_service_account" "worker" {
  account_id = data.terraform_remote_state.control_plane.outputs.runtime_service_account
}

locals {
  worker_egress_cidr = "${data.terraform_remote_state.control_plane.outputs.main_vm_egress_ip}/32"
  worker_subject     = data.google_service_account.worker.unique_id
  # Requested as the identity token's audience, so every Google claim AWS reads matches.
  web_identity_audience = local.worker_subject
  ami_parameter         = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
}

# AWS-managed: a VPC, an internet gateway and a public subnet per zone, all free.
resource "aws_default_vpc" "this" {}

resource "aws_security_group" "trial" {
  name        = "ge-ec2-trial"
  description = "Trial VMs: SSH from the GE worker only"
  vpc_id      = aws_default_vpc.this.id
}

# Port 22 is never open wider than the worker's one address (KTD14).
resource "aws_vpc_security_group_ingress_rule" "worker_ssh" {
  security_group_id = aws_security_group.trial.id
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
  cidr_ipv4         = local.worker_egress_cidr
  description       = "GE worker egress"
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.trial.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
  description       = "Registry pulls and model APIs"
}

# Every instance in the account and region needs IMDSv2 and one hop, so containers on a
# trial VM cannot reach instance metadata (no instance profile is attached anyway).
# The lane's launch also passes HttpTokens=required and hop limit 1 (ec2_lane.py); no IAM
# condition repeats it, since instances get no profile, so metadata holds no credential.
resource "aws_ec2_instance_metadata_defaults" "this" {
  http_tokens                 = "required"
  http_put_response_hop_limit = 1
}

# Keyless (OQ4): the main VM's service account proves itself with a Google identity token.
resource "aws_iam_role" "worker" {
  name = "ge-ec2-worker"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Federated = "accounts.google.com" }
      Action    = "sts:AssumeRoleWithWebIdentity"
      Condition = {
        StringEquals = {
          "accounts.google.com:aud"  = local.worker_subject
          "accounts.google.com:oaud" = local.web_identity_audience
          "accounts.google.com:sub"  = local.worker_subject
        }
      }
    }]
  })
  max_session_duration = 3600
}

locals {
  region_arn = "arn:aws:ec2:${var.region}:${var.account_id}"
  # The lane's tag, sizes and disk cap, read by the worker too (ge_core/ec2_lane.json).
  lane        = jsondecode(file("${path.module}/../../packages/ge-core/src/ge_core/ec2_lane.json"))
  managed_tag = local.lane.managed_tag
}

resource "aws_iam_role_policy" "worker" {
  name = "ge-ec2-lane"
  role = aws_iam_role.worker.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      # No key-pair resource: the lane never sends KeyName. Each job's SSH key reaches
      # the VM through cloud-init user_data (KTD6), so no key pair exists to launch with.
      {
        Sid    = "LaunchIntoTheTrialGroup"
        Effect = "Allow"
        Action = "ec2:RunInstances"
        Resource = [
          "arn:aws:ec2:${var.region}::image/*",
          "${local.region_arn}:subnet/*",
          "${local.region_arn}:network-interface/*",
          aws_security_group.trial.arn,
        ]
      },
      {
        # Even a stolen worker session buys only the lane's own sizes and disk cap.
        # No ec2:Encrypted condition: Harbor's block-device mapping sets no Encrypted flag,
        # so it would refuse launches; trial disks are deleted with the instance.
        Sid      = "LaunchOnlyBoundedVolumes"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.region_arn}:volume/*"
        Condition = {
          NumericLessThanEquals = { "ec2:VolumeSize" = local.lane.max_disk_gib }
        }
      },
      {
        Sid      = "LaunchOnlyTaggedLaneSizes"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.region_arn}:instance/*"
        Condition = {
          StringEquals = {
            "aws:RequestTag/${local.managed_tag.key}" = local.managed_tag.value
            "ec2:InstanceType"                        = [for size in local.lane.instance_types : size.name]
          }
        }
      },
      {
        Sid       = "TagAtLaunch"
        Effect    = "Allow"
        Action    = "ec2:CreateTags"
        Resource  = ["${local.region_arn}:instance/*", "${local.region_arn}:volume/*"]
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        Sid      = "TerminateOnlyLaneInstances"
        Effect   = "Allow"
        Action   = "ec2:TerminateInstances"
        Resource = "${local.region_arn}:instance/*"
        Condition = {
          StringEquals = { "aws:ResourceTag/${local.managed_tag.key}" = local.managed_tag.value }
        }
      },
      {
        Sid    = "Read"
        Effect = "Allow"
        Action = [
          "ec2:DescribeInstances",
          "ec2:DescribeInstanceStatus",
          "ec2:DescribeImages",
          "ec2:DescribeSecurityGroups",
          "ec2:DescribeSecurityGroupRules",
        ]
        Resource = "*"
      },
      {
        Sid      = "ResolveTheAmi"
        Effect   = "Allow"
        Action   = "ssm:GetParameter"
        Resource = "arn:aws:ssm:${var.region}::parameter${local.ami_parameter}"
      },
    ]
  })
}
