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

run "execution_integrations" {
  command = apply
  variables {
    runner_digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_iam_role_policy.central_execution, aws_cloudwatch_log_group.jobs, aws_batch_job_definition.phase]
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
  assert {
    condition = alltrue([for definition in aws_batch_job_definition.phase :
      jsondecode(definition.container_properties).executionRoleArn == aws_iam_role.execution.arn
    ])
    error_message = "Legacy definitions must keep the original execution role ARN."
  }

}


run "central_execution_has_no_ecr_access" {
  command = apply
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_iam_role_policy.central_execution, aws_cloudwatch_log_group.jobs, aws_batch_job_definition.phase]
  }
  variables {
    runner_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/runner@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  assert {
    condition = alltrue(flatten([for statement in jsondecode(aws_iam_role_policy.central_execution.policy).Statement :
      [for action in statement.Action : !startswith(action, "ecr:")]
    ]))
    error_message = "Artifact Registry execution roles must not retain transition ECR permissions."
  }
  assert {
    condition = toset(flatten([for statement in jsondecode(aws_iam_role_policy.central_execution.policy).Statement : statement.Action])) == toset([
      "logs:CreateLogStream", "logs:PutLogEvents", "secretsmanager:GetSecretValue"
    ])
    error_message = "Central runner initialization needs only scoped logs and registry-token reads."
  }
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      contains(statement.Action, "ecr:GetAuthorizationToken")
    ])
    error_message = "Central rollout must preserve ECR access for retained revisions using the original execution role."
  }
  assert {
    condition = alltrue([for definition in aws_batch_job_definition.phase :
      jsondecode(definition.container_properties).executionRoleArn == aws_iam_role.central_execution.arn && !definition.deregister_on_new_revision
    ]) && aws_iam_role.central_execution.arn != aws_iam_role.execution.arn
    error_message = "New central definitions need a distinct least-privilege role while retaining earlier revisions."
  }
}

run "empty_config_preserves_retained_consumers" {
  command = apply
  plan_options {
    target = [aws_iam_role_policy.registry_execution, aws_iam_role_policy.central_execution, aws_cloudwatch_log_group.jobs, aws_batch_job_definition.phase]
  }
  assert {
    condition = anytrue([for statement in jsondecode(aws_iam_role_policy.registry_execution.policy).Statement :
      contains(statement.Action, "ecr:GetAuthorizationToken")
    ])
    error_message = "Empty desired configuration does not prove retained legacy revisions have drained."
  }
}
