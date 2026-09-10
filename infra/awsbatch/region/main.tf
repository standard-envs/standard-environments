locals {
  prefix  = "ge-awsbatch"
  phases  = toset(["agent", "grader"])
  classes = toset(["2", "4", "8", "16", "32"])
  pools = merge({ for phase in local.phases : phase => { phase = phase, cpus = 4 } }, {
    for pair in setproduct(local.phases, setsubtract(local.classes, ["4"])) : "${pair[0]}-${pair[1]}" => { phase = pair[0], cpus = tonumber(pair[1]) }
  })
  zones = slice(data.aws_availability_zones.available.names, 0, min(3, length(data.aws_availability_zones.available.names)))
}
data "aws_availability_zones" "available" { state = "available" }
data "aws_ssm_parameter" "ecs_ami" { name = "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id" }
resource "aws_vpc" "execution" {
  cidr_block           = var.cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = local.prefix }
}
resource "aws_internet_gateway" "execution" { vpc_id = aws_vpc.execution.id }
resource "aws_subnet" "public" {
  vpc_id            = aws_vpc.execution.id
  availability_zone = local.zones[0]
  cidr_block        = cidrsubnet(var.cidr, 4, 0)
}
resource "aws_subnet" "private" {
  for_each                = { for i, z in local.zones : z => i }
  vpc_id                  = aws_vpc.execution.id
  availability_zone       = each.key
  cidr_block              = cidrsubnet(var.cidr, 2, each.value + 1)
  map_public_ip_on_launch = false
}
resource "aws_eip" "nat" { domain = "vpc" }
resource "aws_nat_gateway" "execution" {
  allocation_id = aws_eip.nat.id
  subnet_id     = aws_subnet.public.id
  depends_on    = [aws_internet_gateway.execution]
}
resource "aws_route_table" "public" {
  vpc_id = aws_vpc.execution.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.execution.id
  }
}
resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}
resource "aws_route_table" "private" {
  vpc_id = aws_vpc.execution.id
  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.execution.id
  }
}
resource "aws_route_table_association" "private" {
  for_each       = aws_subnet.private
  subnet_id      = each.value.id
  route_table_id = aws_route_table.private.id
}
resource "aws_vpc_endpoint" "s3" {
  vpc_id          = aws_vpc.execution.id
  service_name    = "com.amazonaws.${var.region}.s3"
  route_table_ids = [aws_route_table.private.id]
}
resource "aws_security_group" "execution" {
  name_prefix = local.prefix
  vpc_id      = aws_vpc.execution.id
  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
resource "aws_s3_bucket" "execution" {
  bucket        = "ge-awsbatch-${var.account_id}-${var.region}"
  force_destroy = false
}
# Phase outputs over 64 MiB upload in parts; a failed upload's parts must not bill forever.
resource "aws_s3_bucket_lifecycle_configuration" "execution" {
  bucket = aws_s3_bucket.execution.id
  rule {
    id     = "abort-incomplete-multipart"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload { days_after_initiation = 1 }
  }
}
resource "aws_s3_bucket_public_access_block" "execution" {
  bucket                  = aws_s3_bucket.execution.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "execution" {
  bucket = aws_s3_bucket.execution.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_s3_bucket_policy" "execution" {
  bucket = aws_s3_bucket.execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Deny", Principal = "*", Action = "s3:*",
    Resource  = [aws_s3_bucket.execution.arn, "${aws_s3_bucket.execution.arn}/*"],
    Condition = { Bool = { "aws:SecureTransport" = "false" } }
  }] })
}
resource "aws_cloudwatch_log_group" "jobs" {
  name              = "/ge/awsbatch/jobs"
  retention_in_days = 14
}
resource "aws_iam_role" "host" {
  name = "${local.prefix}-${var.region}-host"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Principal = { Service = "ec2.amazonaws.com" }, Action = "sts:AssumeRole"
  }] })
}
resource "aws_iam_role_policy" "host" {
  role = aws_iam_role.host.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Resource = "*", Action = [
      "ec2:DescribeTags", "ecs:CreateCluster", "ecs:DeregisterContainerInstance",
      "ecs:DiscoverPollEndpoint", "ecs:Poll", "ecs:RegisterContainerInstance",
      "ecs:StartTelemetrySession", "ecs:UpdateContainerInstancesState", "ecs:Submit*",
      "logs:CreateLogStream", "logs:PutLogEvents"
    ] },
    { Effect = "Allow", Action = "ecs:TagResource", Resource = "*",
    Condition = { StringEquals = { "ecs:CreateAction" = ["CreateCluster", "RegisterContainerInstance"] } } },
    { Effect = "Allow", Action = "ecs:ListTagsForResource", Resource = [
      "arn:aws:ecs:${var.region}:${var.account_id}:task/*/*", "arn:aws:ecs:${var.region}:${var.account_id}:container-instance/*/*"
    ] }
  ] })
}
resource "aws_iam_instance_profile" "host" {
  name = aws_iam_role.host.name
  role = aws_iam_role.host.name
}
resource "aws_iam_role" "phase" {
  for_each = local.phases
  name     = "${local.prefix}-${var.region}-${each.key}"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect    = "Allow", Principal = { Service = "ecs-tasks.amazonaws.com" }, Action = "sts:AssumeRole",
    Condition = { StringEquals = { "aws:SourceAccount" = var.account_id } }
  }] })
}
resource "aws_iam_role_policy" "phase" {
  for_each = local.phases
  role     = aws_iam_role.phase[each.key].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:GetObject"], Resource = concat(["${aws_s3_bucket.execution.arn}/inputs/*", "${aws_s3_bucket.execution.arn}/control/*", "${aws_s3_bucket.execution.arn}/${each.key}/*"], each.key == "grader" ? ["${aws_s3_bucket.execution.arn}/agent/*"] : []) },
    { Effect = "Allow", Action = ["s3:PutObject", "s3:AbortMultipartUpload"], Resource = ["${aws_s3_bucket.execution.arn}/${each.key}/*"] },
    # ListBucket must cover every readable prefix: without it S3 answers a
    # not-yet-written grant.json with 403, not 404, and the runner cannot poll.
    { Effect = "Allow", Action = ["s3:ListBucket"], Resource = [aws_s3_bucket.execution.arn], Condition = { StringLike = { "s3:prefix" = concat(["inputs/*", "control/*", "${each.key}/*"], each.key == "grader" ? ["agent/*"] : []) } } },
    { Effect = "Allow", Action = ["secretsmanager:GetSecretValue"], Resource = ["arn:aws:secretsmanager:${var.region}:${var.account_id}:secret:ge/awsbatch/*/${each.key}-*"] },
  ] })
}
resource "aws_iam_role" "batch" {
  name = "${local.prefix}-${var.region}-batch"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Principal = { Service = "batch.amazonaws.com" }, Action = "sts:AssumeRole"
  }] })
}
resource "aws_iam_role_policy_attachment" "batch" {
  role       = aws_iam_role.batch.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSBatchServiceRole"
}
resource "aws_batch_compute_environment" "phase" {
  for_each     = local.pools
  name         = "${local.prefix}-${each.key}"
  type         = "UNMANAGED"
  state        = "ENABLED"
  service_role = aws_iam_role.batch.arn
  depends_on   = [aws_iam_role_policy_attachment.batch]
}
resource "aws_batch_job_queue" "phase" {
  for_each = local.pools
  name     = "${local.prefix}-${each.key}"
  state    = "ENABLED"
  priority = 1
  compute_environment_order {
    order               = 1
    compute_environment = aws_batch_compute_environment.phase[each.key].arn
  }
}
resource "aws_launch_template" "phase" {
  for_each               = local.pools
  name_prefix            = "${local.prefix}-${each.key}-"
  image_id               = data.aws_ssm_parameter.ecs_ami.value
  update_default_version = true
  vpc_security_group_ids = [aws_security_group.execution.id]
  iam_instance_profile { arn = aws_iam_instance_profile.host.arn }
  block_device_mappings {
    device_name = "/dev/xvda"
    ebs {
      volume_size           = var.disk_gib
      volume_type           = "gp3"
      encrypted             = true
      delete_on_termination = true
    }
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
    instance_metadata_tags      = "enabled"
  }
  instance_initiated_shutdown_behavior = "terminate"
  user_data = base64encode(templatefile("${path.module}/bootstrap.sh.tftpl", {
    cluster = aws_batch_compute_environment.phase[each.key].ecs_cluster_arn
  }))
  tag_specifications {
    resource_type = "instance"
    tags          = { "ge:managed" = "awsbatch", "ge:phase" = each.value.phase, "ge:vcpus" = tostring(each.value.cpus) }
  }
}
resource "aws_batch_job_definition" "phase" {
  for_each = var.runner_image == null ? toset([]) : local.phases
  name     = "${local.prefix}-${each.key}"
  type     = "container"
  # Frozen configurations in other workers still reference earlier revisions.
  deregister_on_new_revision = false
  platform_capabilities      = ["EC2"]
  retry_strategy { attempts = 1 }
  timeout { attempt_duration_seconds = 14400 }
  container_properties = jsonencode({
    image                 = var.runner_image,
    executionRoleArn      = aws_iam_role.central_execution.arn,
    repositoryCredentials = { credentialsParameter = aws_secretsmanager_secret.registry.arn },
    jobRoleArn            = aws_iam_role.phase[each.key].arn,
    resourceRequirements  = [{ type = "VCPU", value = "4" }, { type = "MEMORY", value = "6144" }],
    command               = ["python", "-m", "ge_core.aws_batch.runner"],
    volumes               = [{ name = "docker", host = { sourcePath = "/var/run/docker.sock" } }, { name = "work", host = { sourcePath = "/ge-work" } }],
    mountPoints           = [{ sourceVolume = "docker", containerPath = "/var/run/docker.sock", readOnly = false }, { sourceVolume = "work", containerPath = "/ge-work", readOnly = false }],
    logConfiguration      = { logDriver = "awslogs", options = { "awslogs-group" = aws_cloudwatch_log_group.jobs.name, "awslogs-region" = var.region } }
  })
}
