variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "zone" {
  type = string
}

variable "environment_name" {
  type = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,15}$", var.environment_name))
    error_message = "environment_name must be a lower-case GCP name of at most 16 characters."
  }
}

variable "cloud_sql_instance_name" {
  description = "The existing instance that holds the temporal and temporal_visibility databases."
  type        = string
}

variable "machine_type" {
  # 8 GB: infra/temporal/temporal-server.service sets GOMEMLIMIT=5GiB for this size.
  type    = string
  default = "e2-standard-2"
}

variable "boot_image" {
  type    = string
  default = "debian-cloud/debian-12"
}

variable "boot_disk_gb" {
  type    = number
  default = 20
}

variable "subnet_cidr" {
  type    = string
  default = "10.122.0.0/28"
}

variable "allowed_client_cidrs" {
  description = "Peered ranges whose clients may reach the frontend on 7233 (KTD2)."
  type        = list(string)
  default     = []
}
