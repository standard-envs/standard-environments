variable "account_id" {
  type        = string
  description = "Deploying account, read from STS by scripts/aws_batch_estate.py."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be the 12-digit AWS account the caller is signed into."
  }
}
variable "region" { type = string }
variable "cidr" { type = string }
variable "runner_digest" {
  type     = string
  default  = null
  nullable = true
  validation {
    condition     = var.runner_digest == null ? true : can(regex("^sha256:[0-9a-f]{64}$", var.runner_digest))
    error_message = "runner_digest must be an immutable digest."
  }
}
variable "instance_types" {
  type    = list(string)
  default = ["m6i.large", "m6i.xlarge", "m6i.2xlarge", "m6i.4xlarge", "m6i.8xlarge", "m6a.large", "m6a.xlarge", "m6a.2xlarge", "m6a.4xlarge", "m6a.8xlarge", "r6i.large", "r6i.xlarge", "r6i.2xlarge", "r6i.4xlarge", "r6i.8xlarge", "r6a.large", "r6a.xlarge", "r6a.2xlarge", "r6a.4xlarge", "r6a.8xlarge"]
}

variable "egress_sidecar_digest" {
  type     = string
  default  = null
  nullable = true
  validation {
    condition     = var.egress_sidecar_digest == null ? true : can(regex("^sha256:[0-9a-f]{64}$", var.egress_sidecar_digest))
    error_message = "egress_sidecar_digest must be immutable."
  }
}

variable "disk_gib" {
  type    = number
  default = 100
  validation {
    condition     = var.disk_gib >= 100 && floor(var.disk_gib) == var.disk_gib
    error_message = "disk_gib must be an integer of at least 100."
  }
}

variable "runner_image" {
  type    = string
  default = null
  validation {
    condition     = var.runner_image == null ? true : can(regex("^us-east1-docker[.]pkg[.]dev/general-envs-poc-20260824/ge/[^@]+@sha256:[0-9a-f]{64}$", var.runner_image))
    error_message = "runner_image must name a central Artifact Registry digest."
  }
}
variable "egress_sidecar_image" {
  type    = string
  default = null
  validation {
    condition     = var.egress_sidecar_image == null ? true : can(regex("^us-east1-docker[.]pkg[.]dev/general-envs-poc-20260824/ge/[^@]+@sha256:[0-9a-f]{64}$", var.egress_sidecar_image))
    error_message = "egress_sidecar_image must name a central Artifact Registry digest."
  }
}
