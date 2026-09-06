terraform {
  required_version = "= 1.16.0"
  required_providers {
    aws = { source = "hashicorp/aws", version = "= 6.10.0" }
  }
}
variable "account_id" { default = "304104589301" }
variable "home_region" { default = "us-east-2" }
provider "aws" {
  region              = var.home_region
  allowed_account_ids = [var.account_id]
  default_tags { tags = { "ge:managed" = "awsbatch", "ge:estate" = "development" } }
}
resource "aws_s3_bucket" "state" {
  bucket        = "ge-awsbatch-${var.account_id}-state-${var.home_region}"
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
output "state_bucket" { value = aws_s3_bucket.state.bucket }
