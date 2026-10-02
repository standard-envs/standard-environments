output "security_group_id" {
  description = "GE_EC2__SECURITY_GROUP_ID: the group every trial VM launches in."
  value       = aws_security_group.trial.id
}

output "worker_role_arn" {
  description = "GE_EC2__ROLE_ARN: the role the worker assumes with its Google identity."
  value       = aws_iam_role.worker.arn
}

output "web_identity_audience" {
  description = "GE_EC2__WEB_IDENTITY_AUDIENCE: the identity token audience the role trusts."
  value       = local.web_identity_audience
}

output "ami_parameter" {
  description = "The public SSM parameter the worker may read the Ubuntu AMI id from."
  value       = local.ami_parameter
}

output "managed_tag" {
  description = "The tag every lane VM carries and the only one the worker may terminate."
  value       = local.managed_tag
}
