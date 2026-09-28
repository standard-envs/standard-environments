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

variable "main_vm_hostname" {
  description = "The public hostname the Cloudflare tunnel routes and WorkOS redirects to."
  type        = string
  default     = ""

  validation {
    condition     = var.main_vm_hostname == "" || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.main_vm_hostname))
    error_message = "main_vm_hostname must be a lowercase DNS name."
  }
}

variable "main_vm_machine_type" {
  type    = string
  default = "e2-standard-2"
}

variable "main_vm_scratch_disk_gb" {
  type    = number
  default = 50
}

variable "github_deploy_environment" {
  description = "The GitHub environment whose Deploy workflow may set the main VM's release."
  type        = string
  default     = "production"
}
