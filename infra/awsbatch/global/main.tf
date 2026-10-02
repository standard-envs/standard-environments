terraform {
  required_version = "= 1.16.4"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.10.0" }
  }
}
variable "account_id" {
  type        = string
  description = "Deploying account, read from STS by scripts/aws_batch_estate.py."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be the 12-digit AWS account the caller is signed into."
  }
}
variable "home_region" { type = string }
variable "regions" {
  type        = list(string)
  description = "Regions the worker may acquire hosts in; the estate CLI passes home plus applied regions."
}
variable "runner_image_repositories" {
  type        = list(string)
  default     = []
  description = "Configured runner repositories derived by the estate CLI; empty estates cannot register definitions."
  validation {
    condition     = alltrue([for repository in var.runner_image_repositories : can(regex("^[a-zA-Z0-9.-]+(:[0-9]+)?/[a-zA-Z0-9/_.-]+$", repository))])
    error_message = "Runner repositories must be registry paths without tags, digests or wildcards."
  }
}
provider "aws" {
  region              = var.home_region
  allowed_account_ids = [var.account_id]
  default_tags { tags = { "ge:managed" = "awsbatch", "ge:estate" = "development" } }
}
locals { prefix = "ge-awsbatch" }
resource "aws_s3_bucket" "state" {
  bucket        = "${local.prefix}-${var.account_id}-state-${var.home_region}"
  force_destroy = false
  lifecycle { prevent_destroy = true }
}
resource "aws_s3_bucket_versioning" "state" {
  bucket = aws_s3_bucket.state.id
  versioning_configuration { status = "Enabled" }
}
resource "aws_s3_bucket_public_access_block" "state" {
  bucket                  = aws_s3_bucket.state.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "state" {
  bucket = aws_s3_bucket.state.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_s3_bucket_policy" "state" {
  bucket = aws_s3_bucket.state.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Deny", Principal = "*", Action = "s3:*",
    Resource  = [aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
  }] })
}
# Instant EC2 Fleet needs its service-linked role once per account; created
# here so the worker identity never needs iam:CreateServiceLinkedRole.
resource "aws_iam_service_linked_role" "ec2_fleet" {
  aws_service_name = "ec2fleet.amazonaws.com"
}
# The control-plane worker identity: exactly the calls AwsBatchRunner makes.
resource "aws_iam_user" "worker" {
  name = "${local.prefix}-worker"
}
resource "aws_iam_user_policy_attachment" "worker" {
  user       = aws_iam_user.worker.name
  policy_arn = aws_iam_policy.worker.arn
}
resource "aws_iam_policy" "worker" {
  name = "${local.prefix}-worker"
  policy = jsonencode({ Version = "2012-10-17", Statement = concat([
    { Sid = "Identity", Effect = "Allow", Resource = "*", Action = [
      "sts:GetCallerIdentity", "servicequotas:GetServiceQuota", "servicequotas:ListServiceQuotas",
      "ec2:DescribeInstanceTypes", "ec2:DescribeInstanceTypeOfferings", "ec2:DescribeAvailabilityZones",
      "ec2:DescribeSubnets", "ec2:DescribeInstances", "ec2:DescribeLaunchTemplates", "ec2:DescribeLaunchTemplateVersions",
      "ec2:DescribeFleets", "ec2:DescribeFleetInstances",
      "batch:DescribeJobs", "batch:ListJobs", "batch:DescribeJobDefinitions"
    ] },
    # Acquisition is fenced three ways: estate regions only, a ge-awsbatch
    # launch template, and the ge:managed tag on every fleet and instance.
    { Sid = "AcquireInputs", Effect = "Allow", Action = ["ec2:CreateFleet", "ec2:RunInstances"], Resource = [
      "arn:aws:ec2:*:${var.account_id}:launch-template/*", "arn:aws:ec2:*:${var.account_id}:subnet/*",
      "arn:aws:ec2:*:${var.account_id}:security-group/*", "arn:aws:ec2:*:${var.account_id}:network-interface/*",
      "arn:aws:ec2:*:${var.account_id}:volume/*", "arn:aws:ec2:*::image/*"
    ], Condition = { StringEquals = { "aws:RequestedRegion" = var.regions } } },
    # An instant fleet launches its instances synchronously, so CreateFleet is
    # authorized against instance/* too (PR 248 live rerun ee83a4c0).
    { Sid      = "AcquireManagedFleets", Effect = "Allow", Action = ["ec2:CreateFleet"],
      Resource = ["arn:aws:ec2:*:${var.account_id}:fleet/*", "arn:aws:ec2:*:${var.account_id}:instance/*"],
    Condition = { StringEquals = { "aws:RequestedRegion" = var.regions, "aws:RequestTag/ge:managed" = "awsbatch" } } },
    { Sid = "AcquireManagedInstances", Effect = "Allow", Action = ["ec2:RunInstances"], Resource = "arn:aws:ec2:*:${var.account_id}:instance/*",
      Condition = {
        StringEquals = { "aws:RequestedRegion" = var.regions, "aws:RequestTag/ge:managed" = "awsbatch" },
        ArnLike      = { "ec2:LaunchTemplate" = "arn:aws:ec2:*:${var.account_id}:launch-template/*" }
    } },
    { Sid = "TagOnLaunch", Effect = "Allow", Action = ["ec2:CreateTags"], Resource = "*",
    Condition = { StringEquals = { "ec2:CreateAction" = ["RunInstances", "CreateFleet"] } } },
    { Sid      = "ReleaseOwnHosts", Effect = "Allow", Action = ["ec2:TerminateInstances"],
      Resource = "arn:aws:ec2:*:${var.account_id}:instance/*",
    Condition = { StringEquals = { "aws:RequestedRegion" = var.regions, "aws:ResourceTag/ge:managed" = "awsbatch" } } },
    { Sid      = "PassHostRole", Effect = "Allow", Action = ["iam:PassRole"],
      Resource = "arn:aws:iam::${var.account_id}:role/${local.prefix}-*-host",
    Condition = { StringEquals = { "iam:PassedToService" = "ec2.amazonaws.com" } } },
    { Sid = "PassPhaseRoles", Effect = "Allow", Action = ["iam:PassRole"], Resource = [
      "arn:aws:iam::${var.account_id}:role/${local.prefix}-*-agent",
      "arn:aws:iam::${var.account_id}:role/${local.prefix}-*-grader",
      "arn:aws:iam::${var.account_id}:role/${local.prefix}-*-registry-execution"
    ], Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } } },
    { Sid = "LeaseHosts", Effect = "Allow", Action = [
      "ecs:ListContainerInstances", "ecs:DescribeContainerInstances", "ecs:UpdateContainerInstancesState"
      ], Resource = [
      "arn:aws:ecs:*:${var.account_id}:cluster/${local.prefix}-*",
      "arn:aws:ecs:*:${var.account_id}:container-instance/${local.prefix}-*/*"
    ] },
    { Sid = "RunPhases", Effect = "Allow", Action = ["batch:SubmitJob", "batch:TerminateJob", "batch:TagResource"], Resource = [
      "arn:aws:batch:*:${var.account_id}:job-queue/${local.prefix}-*",
      "arn:aws:batch:*:${var.account_id}:job-definition/${local.prefix}-*",
      "arn:aws:batch:*:${var.account_id}:job/*"
    ] },
    # _advance re-reads a grader secret it created to recreate it in another region.
    { Sid      = "CopyGraderSecrets", Effect = "Allow", Action = ["secretsmanager:GetSecretValue"],
      Resource = "arn:aws:secretsmanager:*:${var.account_id}:secret:ge/awsbatch/*/grader-*",
    Condition = { StringEquals = { "aws:RequestedRegion" = var.regions } } },
    { Sid = "PhaseSecrets", Effect = "Allow", Action = [
      "secretsmanager:CreateSecret", "secretsmanager:DescribeSecret", "secretsmanager:PutSecretValue",
      "secretsmanager:DeleteSecret", "secretsmanager:TagResource"
      ], Resource = "arn:aws:secretsmanager:*:${var.account_id}:secret:ge/awsbatch/*",
    Condition = { StringEquals = { "aws:RequestedRegion" = var.regions } } },
    { Sid = "EstateBuckets", Effect = "Allow", Action = ["s3:ListBucket", "s3:GetBucketLocation", "s3:ListBucketMultipartUploads"],
    Resource = "arn:aws:s3:::${local.prefix}-${var.account_id}-*" },
    { Sid = "EstateObjects", Effect = "Allow", Action = [
      "s3:GetObject", "s3:GetObjectAttributes", "s3:PutObject", "s3:DeleteObject",
      "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"
    ], Resource = "arn:aws:s3:::${local.prefix}-${var.account_id}-*/*" },
    { Sid = "RegistryCredentials", Effect = "Allow", Action = ["secretsmanager:GetSecretValue", "secretsmanager:PutSecretValue"],
    Resource = [for region in var.regions : "arn:aws:secretsmanager:${region}:${var.account_id}:secret:ge/registry/awsbatch/${region}-*"] },
    # The Terraform state bucket shares the prefix; the runtime never touches it.
    { Sid = "NeverTerraformState", Effect = "Deny", Action = "s3:*", Resource = [
      aws_s3_bucket.state.arn, "${aws_s3_bucket.state.arn}/*"
    ] }
    ], length(var.runner_image_repositories) == 0 ? [] : [
    { Sid      = "PrepareRunnerDefinitions", Effect = "Allow", Action = ["batch:RegisterJobDefinition"],
      Resource = "arn:aws:batch:*:${var.account_id}:job-definition/${local.prefix}-*",
      Condition = {
        StringEquals = { "aws:RequestedRegion" = var.regions },
        StringLike   = { "batch:Image" = [for repository in var.runner_image_repositories : "${repository}@sha256:*"] },
        BoolIfExists = { "batch:Privileged" = "false" }
      }
    }
  ]) })
}
output "state_bucket" { value = aws_s3_bucket.state.bucket }
output "worker_user" { value = aws_iam_user.worker.name }
