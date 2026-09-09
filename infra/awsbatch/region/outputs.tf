output "configuration" {
  value = {
    disk_gib             = var.disk_gib
    region               = var.region
    bucket               = aws_s3_bucket.execution.bucket
    agent_queue          = aws_batch_job_queue.phase["agent"].arn
    grader_queue         = aws_batch_job_queue.phase["grader"].arn
    agent_template       = aws_launch_template.phase["agent"].id
    grader_template      = aws_launch_template.phase["grader"].id
    agent_definition     = try(aws_batch_job_definition.phase["agent"].arn, "")
    grader_definition    = try(aws_batch_job_definition.phase["grader"].arn, "")
    agent_cluster        = aws_batch_compute_environment.phase["agent"].ecs_cluster_arn
    grader_cluster       = aws_batch_compute_environment.phase["grader"].ecs_cluster_arn
    subnets              = { for zone, subnet in aws_subnet.private : zone => subnet.id }
    instance_types       = var.instance_types
    registry_secret_arn  = aws_secretsmanager_secret.registry.arn
    runner_image         = var.runner_image != null ? var.runner_image : var.runner_digest == null ? "" : "${aws_ecr_repository.images.repository_url}@${var.runner_digest}"
    egress_sidecar_image = var.egress_sidecar_image != null ? var.egress_sidecar_image : var.egress_sidecar_digest == null ? "" : "${aws_ecr_repository.images.repository_url}@${var.egress_sidecar_digest}"
    enabled              = (var.runner_image != null || var.egress_sidecar_image != null) ? (var.runner_image != null && var.egress_sidecar_image != null) : (var.runner_digest != null && var.egress_sidecar_digest != null)
    pools = { for cpus in local.classes : cpus => {
      agent_queue     = aws_batch_job_queue.phase[cpus == "4" ? "agent" : "agent-${cpus}"].arn
      grader_queue    = aws_batch_job_queue.phase[cpus == "4" ? "grader" : "grader-${cpus}"].arn
      agent_cluster   = aws_batch_compute_environment.phase[cpus == "4" ? "agent" : "agent-${cpus}"].ecs_cluster_arn
      grader_cluster  = aws_batch_compute_environment.phase[cpus == "4" ? "grader" : "grader-${cpus}"].ecs_cluster_arn
      agent_template  = aws_launch_template.phase[cpus == "4" ? "agent" : "agent-${cpus}"].id
      grader_template = aws_launch_template.phase[cpus == "4" ? "grader" : "grader-${cpus}"].id
    } }
  }
}
output "repository" { value = aws_ecr_repository.images.repository_url }
