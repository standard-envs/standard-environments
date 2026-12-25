variable "project_id" {
  type = string
}

variable "region" {
  type = string
}

# The detailed billing export the `ge-billing` job imports, `project.dataset.table`.
# The same export GE_API_BILLING_EXPORT_TABLE names for the month close.
variable "billing_export_table" {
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

# Where every alert in this root is emailed: TF_VAR_alert_email, from the root .env or the
# Deploy secret. No default, so an unset variable stops the plan; an empty one is not caught.
variable "alert_email" {
  type = string
}

# The tunnel's public hostname, which the uptime checks in alerting.tf probe.
variable "public_web_host" {
  type    = string
  default = "dev.standardenvs.com"
}

variable "github_deploy_environment" {
  description = "The GitHub environment whose Deploy workflow may set the main VM's release."
  type        = string
  default     = "production"
}


# Contributors on shared data (developers.tf): short name => `user:<email>` login, from TF_VAR_developers.
# Each name becomes ge-dev-<name>; after apply, run grant_developer.sql for each new row.
variable "developers" {
  type = map(string)
}

# One pull subscription per name, the stack's `Settings.deployment` (GE_DEPLOYMENT_NAME,
# else GE_ENVIRONMENT_NAME). Production runs as `prod`; infra/gcpbatch has the same variable.
variable "event_deployments" {
  type    = set(string)
  default = ["prod"]
  validation {
    condition     = alltrue([for d in var.event_deployments : can(regex("^[a-z][a-z0-9-]*$", d))])
    error_message = "event_deployments must be lowercase deployment names (letters, digits, hyphens)."
  }
}

variable "sandbox_settings_enabled" {
  description = "Pass infra/sandboxes outputs to main VM metadata; off keeps them unset."
  type        = bool
  default     = false
}
