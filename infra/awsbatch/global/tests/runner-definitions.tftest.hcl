mock_provider "aws" {
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::ge-test-state" }
  }
}

variables {
  account_id = "123456789012"
  home_region = "us-east-2"
  regions = ["us-east-2"]
  runner_image_repositories = ["registry.example/ge/aws-runner"]
}

run "runner_definition_policy" {
  command = apply
  plan_options { target = [aws_iam_policy.worker] }
  assert {
    condition = length([for statement in jsondecode(aws_iam_policy.worker.policy).Statement : statement if statement.Sid == "PrepareRunnerDefinitions"]) == 1 && alltrue([for statement in jsondecode(aws_iam_policy.worker.policy).Statement :
      statement.Condition.StringLike["batch:Image"] == ["registry.example/ge/aws-runner@sha256:*"] &&
      statement.Condition.BoolIfExists["batch:Privileged"] == "false"
      if statement.Sid == "PrepareRunnerDefinitions"
    ])
    error_message = "Registration must require the configured immutable runner repository and refuse privileged containers."
  }
}

run "empty_estate_cannot_register" {
  command = apply
  variables { runner_image_repositories = [] }
  plan_options { target = [aws_iam_policy.worker] }
  assert {
    condition = !contains([for statement in jsondecode(aws_iam_policy.worker.policy).Statement : statement.Sid], "PrepareRunnerDefinitions")
    error_message = "An unconfigured estate must have no image registration permission."
  }
}
