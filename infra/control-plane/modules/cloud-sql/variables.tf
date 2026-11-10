variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "environment_name" {
  type = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,15}$", var.environment_name))
    error_message = "environment_name must be a lower-case GCP name of at most 16 characters."
  }
}

variable "database_name" {
  type = string
}

variable "database_collation" {
  description = "libc collation matching the source GE database; cutover independently verifies locale compatibility."
  type        = string
}

variable "database_version" {
  type = string

  validation {
    condition     = var.database_version == "POSTGRES_18"
    error_message = "The GE control-plane database is pinned to PostgreSQL 18."
  }
}

variable "tier" {
  type = string
}

variable "disk_size_gb" {
  type = number

  validation {
    condition     = var.disk_size_gb >= 20
    error_message = "Cloud SQL disk_size_gb must be at least 20 GiB."
  }
}

variable "availability_type" {
  type = string

  validation {
    condition     = contains(["ZONAL", "REGIONAL"], var.availability_type)
    error_message = "availability_type must be ZONAL or REGIONAL."
  }
}

variable "backup_start_time" {
  type = string

  validation {
    condition     = can(regex("^(?:[01][0-9]|2[0-3]):[0-5][0-9]$", var.backup_start_time))
    error_message = "backup_start_time must use 24-hour HH:MM format in UTC."
  }
}

variable "operator_impersonator_member" {
  description = "Single IAM member allowed to impersonate the runtime and migrator service accounts."
  type        = string

  validation {
    condition     = can(regex("^(user|serviceAccount):[^[:space:]]+$", var.operator_impersonator_member))
    error_message = "operator_impersonator_member must be one user: or serviceAccount: IAM member."
  }
}

variable "logical_decoding_enabled" {
  description = "Enable pgoutput for the optional Zero pilot; Cloud SQL restarts when this flag changes."
  type        = bool
  default     = false
}

variable "private_network" {
  description = "VPC the instance also takes a private address on, or null for public only; adding it restarts the instance."
  type        = string
  default     = null
}
