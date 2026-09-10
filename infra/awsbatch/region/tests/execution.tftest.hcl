mock_provider "aws" {
  override_during = plan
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

variables {
  account_id = "123456789012"
  region     = "us-east-2"
  cidr       = "10.10.0.0/16"
}

run "execution_integrations" {
  command = plan
  variables {
    runner_digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_cloudwatch_log_group.jobs]
  }

  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      contains(statement.Action, "logs:CreateLogStream") && contains(statement.Action, "logs:PutLogEvents") &&
      statement.Resource == ["${aws_cloudwatch_log_group.jobs.arn}:*"]
    ])
    error_message = "The execution role must create and write streams in the Batch log group."
  }
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      contains(statement.Action, "ecr:GetAuthorizationToken") && statement.Resource == ["*"]
    ])
    error_message = "The execution role must authenticate the retained ECR fallback."
  }
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      alltrue([for action in ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"] : contains(statement.Action, action)]) &&
      statement.Resource == ["arn:aws:ecr:us-east-2:123456789012:repository/ge-awsbatch"]
    ])
    error_message = "ECR layer reads must be scoped to the legacy runner repository."
  }
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      contains(statement.Action, "secretsmanager:GetSecretValue") && statement.Resource == [aws_secretsmanager_secret.registry.arn]
    ])
    error_message = "Only the registry token secret belongs in the execution role."
  }
}


run "central_execution_has_no_ecr_access" {
  command = plan
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_cloudwatch_log_group.jobs]
  }
  variables {
    runner_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  assert {
    condition = alltrue(flatten([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      [for action in statement.Action : !startswith(action, "ecr:")]
    ]))
    error_message = "Artifact Registry execution roles must not retain transition ECR permissions."
  }
  assert {
    condition = toset(flatten([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement : statement.Action])) == toset([
      "logs:CreateLogStream", "logs:PutLogEvents", "secretsmanager:GetSecretValue"
    ])
    error_message = "Central runner initialization needs only scoped logs and registry-token reads."
  }
}

run "empty_bootstrap_has_no_ecr_access" {
  command = plan
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_cloudwatch_log_group.jobs]
  }
  assert {
    condition = alltrue(flatten([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      [for action in statement.Action : !startswith(action, "ecr:")]
    ]))
    error_message = "An empty bootstrap has no legacy runner requiring ECR access."
  }
}
