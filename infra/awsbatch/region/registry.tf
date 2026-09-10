resource "aws_secretsmanager_secret" "registry" {
  name        = "ge/registry/awsbatch/${var.region}"
  description = "Short-lived Artifact Registry puller token; value managed by the worker"
}
resource "aws_iam_role" "execution" {
  name = "${local.prefix}-${var.region}-execution"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole",
    Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } }
  }] })
}
resource "aws_iam_role_policy" "registry_execution" {
  role = aws_iam_role.execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.registry_execution_integrations, [
    { Effect = "Allow", Action = ["ecr:GetAuthorizationToken"], Resource = ["*"] },
    { Effect = "Allow", Action = ["ecr:BatchCheckLayerAvailability", "ecr:GetDownloadUrlForLayer", "ecr:BatchGetImage"], Resource = ["arn:aws:ecr:${var.region}:${var.account_id}:repository/ge-awsbatch"] }
  ]) })
}
resource "aws_iam_role" "central_execution" {
  name               = "${local.prefix}-${var.region}-registry-execution"
  assume_role_policy = aws_iam_role.execution.assume_role_policy
}
resource "aws_iam_role_policy" "central_execution" {
  role   = aws_iam_role.central_execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = local.registry_execution_integrations })
}
output "registry_secret_arn" { value = aws_secretsmanager_secret.registry.arn }

locals {
  registry_execution_integrations = [
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = [aws_secretsmanager_secret.registry.arn] },
    { Effect = "Allow", Action = ["logs:CreateLogStream", "logs:PutLogEvents"], Resource = ["${aws_cloudwatch_log_group.jobs.arn}:*"] }
  ]
  registry_pull_hosts = toset([
    "us-east1-docker.pkg.dev", "storage.googleapis.com", "sts.googleapis.com",
    "iamcredentials.googleapis.com", "oauth2.googleapis.com"
  ])
}
output "registry_pull_hosts" { value = sort(tolist(local.registry_pull_hosts)) }
