variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

variable "tier" {
  type = string
}

variable "disk_size_gb" {
  type = number
}

variable "backup_start_time" {
  type = string
}

variable "operator_impersonator_member" {
  type = string
}

variable "database_collation" {
  type = string
}

variable "github_repository" {
  description = "Repository allowed to run approved database migrations."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must be an owner/repository slug."
  }
}

variable "github_repository_id" {
  description = "Immutable GitHub repository ID allowed to migrate."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_id))
    error_message = "github_repository_id must be numeric."
  }
}

variable "github_repository_owner_id" {
  description = "Immutable GitHub repository owner ID allowed to migrate."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_owner_id))
    error_message = "github_repository_owner_id must be numeric."
  }
}

variable "github_oidc_subject_prefix" {
  description = "Immutable OIDC subject prefix reported by GitHub for the repository."
  type        = string

  validation {
    condition     = can(regex("^repo:[A-Za-z0-9_.-]+@[0-9]+/[A-Za-z0-9_.-]+@[0-9]+$", var.github_oidc_subject_prefix))
    error_message = "github_oidc_subject_prefix must use GitHub's immutable repo owner/name ID format."
  }
}

variable "github_migration_environment" {
  description = "Protected GitHub Environment that approves database migrations."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+$", var.github_migration_environment))
    error_message = "github_migration_environment must be a GitHub environment name."
  }
}

variable "github_migration_approver_id" {
  description = "Immutable GitHub actor ID allowed to approve a migration dispatch."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+$", var.github_migration_approver_id))
    error_message = "github_migration_approver_id must be numeric."
  }
}

variable "main_vm_enabled" {
  description = "Create the main VM (production). Off until the principal turns it on."
  type        = bool
  default     = false
}

variable "main_vm_machine_type" {
  type    = string
  default = "e2-standard-2"
}

variable "main_vm_scratch_disk_gb" {
  type    = number
  default = 50
}

# Where the main VM and database dump alerts are emailed; supplied at apply time.
# No main_vm_alert_email alias (#533 review): it was never set in any tfvars, environment
# or apply before this rename, so there is no delivery to keep.
variable "alert_email" {
  type    = string
  default = null
}

variable "github_deploy_environment" {
  description = "The GitHub environment whose Deploy workflow may set the main VM's release."
  type        = string
  default     = "production"
}

# The db-dump image by digest (build_hosted_image.py db-dump); no job until it is set.
variable "db_dump_image" {
  type    = string
  default = null

  validation {
    condition     = var.db_dump_image == null || can(regex("@sha256:[0-9a-f]{64}$", var.db_dump_image))
    error_message = "db_dump_image must be digest-pinned."
  }

  # Its alerts need somewhere to go, and local.auto.tfvars is absent from other worktrees.
  validation {
    condition     = var.db_dump_image == null || var.alert_email != null
    error_message = "db_dump_image needs alert_email (local.auto.tfvars or TF_VAR_alert_email), or a failed night is silent."
  }
}
