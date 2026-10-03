variable "account_id" {
  type        = string
  description = "The AWS account the lane launches in; the provider refuses any other."
  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must be a 12-digit AWS account id."
  }
}

variable "region" {
  type        = string
  description = "Where trial VMs launch: the default VPC here takes them (KTD10)."
}

variable "project_id" {
  type        = string
  description = "The GCP project whose control-plane state names the worker."
}

variable "control_plane_state_bucket" {
  type        = string
  description = "The GCS bucket holding control-plane/dev state."
}
