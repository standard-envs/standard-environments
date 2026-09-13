variable "project_id" { type = string }

variable "region" {
  type    = string
  default = "us-east1"
}

variable "environment_name" {
  type    = string
  default = "poc"
}

# Mirrored from ghcr.io/berriai/litellm-database:v1.97.0; Cloud Run pulls only
# from Artifact Registry, and the digest keeps it exactly what was reviewed.
variable "litellm_image" {
  type    = string
  default = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/litellm-database@sha256:0433844d0035ff72d75339bbb5ccb5942662958ba237e5c4c4b0696ecb2eef49"
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.litellm_image))
    error_message = "litellm_image must be digest-pinned."
  }
}

variable "catalog_sync_image" {
  description = "Digest-pinned image for the CheaperInference catalog Cloud Run Job."
  type        = string
  default     = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/catalog-sync@sha256:0de0e0c0c9f91248ac5327236c520a0848bddf04210a2b103ebce3568352da1a"
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.catalog_sync_image))
    error_message = "catalog_sync_image must be digest-pinned."
  }
}

variable "runtime_proxy_image" {
  description = "Digest-pinned public inference facade image."
  type        = string
  default     = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/gateway-runtime@sha256:f285a3cafeaaae5c28e03cf14b8dd94260a3fdd2f299ab6d7c133c62215143d7"
  validation {
    condition     = can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/.+@sha256:[0-9a-f]{64}$", var.runtime_proxy_image))
    error_message = "runtime_proxy_image must be an Artifact Registry digest."
  }
}

variable "runtime_edge_domain" {
  description = "DNS hostname for the staged HTTPS runtime edge; null leaves edge resources absent."
  type        = string
  default     = null
  validation {
    condition = var.runtime_edge_domain == null || (
      can(regex("^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$", var.runtime_edge_domain)) &&
      length(var.runtime_edge_domain) <= 253
    )
    error_message = "runtime_edge_domain must be null or a lowercase DNS hostname without a scheme or path."
  }
}

variable "runtime_edge_cutover_enabled" {
  description = "Route runtime output through the protected edge without yet restricting direct Cloud Run ingress."
  type        = bool
  default     = false
  validation {
    condition     = !var.runtime_edge_cutover_enabled || var.runtime_edge_domain != null
    error_message = "runtime_edge_cutover_enabled requires runtime_edge_domain."
  }
}

variable "runtime_edge_ingress_restricted" {
  description = "Reject direct public Cloud Run traffic after callers use the protected runtime output."
  type        = bool
  default     = false
  validation {
    condition     = !var.runtime_edge_ingress_restricted || var.runtime_edge_cutover_enabled
    error_message = "runtime_edge_ingress_restricted requires runtime_edge_cutover_enabled."
  }
}

variable "runtime_edge_log_sample_rate" {
  description = "Fraction of protected runtime requests emitted to load-balancer logs."
  type        = number
  default     = 0.1
  validation {
    condition     = var.runtime_edge_log_sample_rate >= 0 && var.runtime_edge_log_sample_rate <= 1
    error_message = "runtime_edge_log_sample_rate must be between 0 and 1."
  }
}

variable "runtime_edge_rate_limit_requests_per_minute" {
  description = "Per-source-IP request ceiling; size this above the aggregate traffic of jobs sharing one Cloud NAT address."
  type        = number
  default     = 6000
  validation {
    condition     = var.runtime_edge_rate_limit_requests_per_minute >= 1 && var.runtime_edge_rate_limit_requests_per_minute <= 1000000
    error_message = "runtime_edge_rate_limit_requests_per_minute must be between 1 and 1000000."
  }
}

variable "runtime_edge_ban_requests_per_minute" {
  description = "Per-source-IP request count that triggers a five-minute Cloud Armor ban."
  type        = number
  default     = 12000
  validation {
    condition = (
      var.runtime_edge_ban_requests_per_minute > var.runtime_edge_rate_limit_requests_per_minute &&
      var.runtime_edge_ban_requests_per_minute <= 1000000
    )
    error_message = "runtime_edge_ban_requests_per_minute must be greater than the rate-limit ceiling and no more than 1000000."
  }
}

variable "management_invoker_members" {
  description = "Additional IAM members allowed to call LiteLLM management directly."
  type        = set(string)
  default     = []
  validation {
    condition = alltrue([
      for member in var.management_invoker_members :
      can(regex("^(serviceAccount|user|group):[^[:space:]]+$", member))
    ])
    error_message = "management_invoker_members entries must be explicit IAM principals."
  }
}

variable "control_plane_impersonator_members" {
  description = "IAM members allowed to impersonate the canonical LiteLLM management client."
  type        = set(string)
  default     = []
  validation {
    condition = alltrue([
      for member in var.control_plane_impersonator_members :
      can(regex("^(serviceAccount|user|group):[^[:space:]]+$", member))
    ])
    error_message = "control_plane_impersonator_members entries must be explicit IAM principals."
  }
}

variable "legacy_public_management_enabled" {
  description = "Temporary first-stage cutover switch; false is the secure steady state."
  type        = bool
  default     = false
}

# Upstream provider credential the gateway spends; pass as TF_VAR_openrouter_api_key.
variable "openrouter_api_key" {
  type      = string
  sensitive = true
}

# CheaperInference operator key; pass as TF_VAR_cheaperinference_api_key.
variable "cheaperinference_api_key" {
  type      = string
  sensitive = true
}

variable "min_instances" {
  type    = number
  default = 1
}

variable "max_instances" {
  type    = number
  default = 20
}

variable "sql_tier" {
  type    = string
  default = "db-f1-micro"
}
