variable "project_id" { type = string }

variable "region" { type = string }

variable "hub_origins" {
  description = "Exact HTTPS origins of Hubs that upload State Packs."
  type        = set(string)
  default     = ["https://dev.standardenvs.com"]
  nullable    = false
  validation {
    condition = length(var.hub_origins) > 0 && alltrue([
      for origin in var.hub_origins : can(regex("^https://[a-z0-9-]+(\\.[a-z0-9-]+)*(:[0-9]+)?$", origin))
    ])
    error_message = "Use exact HTTPS Hub origins without wildcards, credentials or paths."
  }
}

variable "cloud_sql_instance" {
  description = "The app's instance (infra/control-plane/dev), which also holds this service's database."
  type        = string
}

# One pull subscription per name, which is the stack's `Settings.deployment`. Production runs as `prod`.
variable "event_deployments" {
  type    = set(string)
  default = ["prod"]
  validation {
    condition     = alltrue([for d in var.event_deployments : can(regex("^[a-z][a-z0-9-]*$", d))])
    error_message = "event_deployments must be lowercase deployment names (letters, digits, hyphens)."
  }
}

variable "github_repository_owner_id" {
  description = "Numeric id of the organization that owns the service's repository."
  type        = string
  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_owner_id))
    error_message = "github_repository_owner_id must be numeric."
  }
}

# Deploy passes this and the id from secrets, because its logs are public. An unset secret
# arrives as an empty string, which the validation refuses.
variable "refinement_repository" {
  description = "owner/name of the private repository that builds and deploys the service."
  type        = string
  sensitive   = true
  validation {
    condition     = can(regex("^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$", var.refinement_repository))
    error_message = "refinement_repository must be owner/name; set the TF_VAR_REFINEMENT_REPOSITORY secret."
  }
}

variable "refinement_repository_id" {
  description = "Numeric id of that repository, which a renamed or recreated one does not keep."
  type        = string
  sensitive   = true
  validation {
    condition     = can(regex("^[0-9]+$", var.refinement_repository_id))
    error_message = "refinement_repository_id must be numeric; set the TF_VAR_REFINEMENT_REPOSITORY_ID secret."
  }
}
