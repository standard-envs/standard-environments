mock_provider "aws" {
  override_during = apply
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/test" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-2a", "us-east-2b", "us-east-2c"] }
  }
  mock_data "aws_ssm_parameter" {
    defaults = { value = "ami-0123456789abcdef0" }
  }
  mock_resource "aws_cloudwatch_log_group" {
    defaults = { arn = "arn:aws:logs:us-east-2:123456789012:log-group:/ge/awsbatch/jobs" }
  }
  mock_resource "aws_secretsmanager_secret" {
    defaults = { arn = "arn:aws:secretsmanager:us-east-2:123456789012:secret:ge/registry/awsbatch/us-east-2-test" }
  }
}

override_resource {
  target          = aws_iam_role.central_execution
  values          = { arn = "arn:aws:iam::123456789012:role/central-registry-execution" }
  override_during = apply
}

variables {
  account_id = "123456789012"
  region     = "us-east-2"
  cidr       = "10.10.0.0/16"
}

run "empty_retired_estate" {
  command = apply
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_iam_role_policy.central_execution, aws_cloudwatch_log_group.jobs, aws_batch_job_definition.phase]
  }
  assert {
    condition = length(aws_batch_job_definition.phase) == 0
    error_message = "Empty bootstrap must not create runnable job definitions."
  }
  assert {
    condition = alltrue([for policy in [aws_iam_role_policy.registry_execution.policy, aws_iam_role_policy.central_execution.policy] :
      toset(flatten([for statement in jsondecode(policy).Statement : statement.Action])) == toset([
        "logs:CreateLogStream", "logs:PutLogEvents", "secretsmanager:GetSecretValue"
      ])
    ])
    error_message = "Both retained and central roles must have only log and registry-secret permissions after retirement."
  }
  assert {
    condition = alltrue([for policy in [aws_iam_role_policy.registry_execution.policy, aws_iam_role_policy.central_execution.policy] :
      anytrue([for statement in jsondecode(policy).Statement :
        contains(statement.Action, "logs:CreateLogStream") && contains(statement.Action, "logs:PutLogEvents") &&
        statement.Resource == ["${aws_cloudwatch_log_group.jobs.arn}:*"]
      ]) && anytrue([for statement in jsondecode(policy).Statement :
        contains(statement.Action, "secretsmanager:GetSecretValue") && statement.Resource == [aws_secretsmanager_secret.registry.arn]
      ])
    ])
    error_message = "Both role policies must scope logs and token access to the regional resources."
  }
}

run "central_retired_estate" {
  command = apply
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_iam_role_policy.central_execution, aws_cloudwatch_log_group.jobs, aws_batch_job_definition.phase]
  }
  variables {
    runner_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    egress_sidecar_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/sidecar@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  }
  assert {
    condition = length(aws_batch_job_definition.phase) == 2 && alltrue([for definition in aws_batch_job_definition.phase :
      jsondecode(definition.container_properties).executionRoleArn == aws_iam_role.central_execution.arn &&
      jsondecode(definition.container_properties).image == var.runner_image &&
      jsondecode(definition.container_properties).repositoryCredentials.credentialsParameter == aws_secretsmanager_secret.registry.arn &&
      !definition.deregister_on_new_revision
    ]) && aws_iam_role.central_execution.arn != aws_iam_role.execution.arn
    error_message = "Both central phase definitions must use the distinct registry role and token while retaining earlier revisions."
  }
  assert {
    condition = alltrue([for policy in [aws_iam_role_policy.registry_execution.policy, aws_iam_role_policy.central_execution.policy] :
      toset(flatten([for statement in jsondecode(policy).Statement : statement.Action])) == toset([
        "logs:CreateLogStream", "logs:PutLogEvents", "secretsmanager:GetSecretValue"
      ])
    ]) && aws_iam_role.execution.name == "ge-awsbatch-us-east-2-execution"
    error_message = "Retirement must remove ECR grants from both roles while preserving the original role identity."
  }
}
