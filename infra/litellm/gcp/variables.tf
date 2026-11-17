variable "project_id" { type = string }

variable "region" {
  type    = string
  default = "us-east1"
}

variable "environment_name" {
  type    = string
  default = "poc"
}

# Mirrored from ghcr.io/berriai/litellm-database:v1.100.4; Cloud Run pulls only
# from Artifact Registry, and the digest keeps it exactly what was reviewed.
variable "litellm_image" {
  type    = string
  default = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/litellm-database@sha256:f26600d9dd1ddb524e4a2c3960a91e75e0efc8d66b6f6b9231d2d495728748c2"
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.litellm_image))
    error_message = "litellm_image must be digest-pinned."
  }
}

variable "catalog_sync_image" {
  description = "Digest-pinned image for the catalog sync Cloud Run jobs."
  type        = string
  default     = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/catalog-sync@sha256:44f271fb330d3e9bee843a67e8a9e072ba9e160eb6579a130b4e00c0df521e69"
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.catalog_sync_image))
    error_message = "catalog_sync_image must be digest-pinned."
  }
}

# Built from facade source sha256:6df5786f2222ebb23be18537032ec5c1016cc9713bf79180a6e4c1d23aa7d94b
# by scripts/build_gateway_runtime_image.py on beast; cli/tests/test_gateway_runtime_pin.py fails when they differ.
variable "runtime_proxy_image" {
  description = "Digest-pinned public inference facade image."
  type        = string
  # Review 2026-11-17: the pin test checks only the source sha above, because builds are not
  # reproducible. A re-pin checks the digest by hand: both values come from one build run,
  # and `gcloud artifacts docker images describe` must find the digest in the registry.
  default = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/gateway-runtime@sha256:3448f855246be0a3ab39965489adf745eaf54de8ba0947737401532ead85b2f6"
  validation {
    condition     = can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/.+@sha256:[0-9a-f]{64}$", var.runtime_proxy_image))
    error_message = "runtime_proxy_image must be an Artifact Registry digest."
  }
}

variable "runtime_public_domain" {
  description = "Public name for the inference facade; empty maps no domain."
  type        = string
  default     = ""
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

# The API's public origin, `/api` included, that LiteLLM's hook asks for saved keys.
variable "api_base_url" {
  type    = string
  default = null
}

# One: LiteLLM takes about 60 s to start (measured 2026-11-10) and the worker's control
# calls allow 10 s, so the gateway stays warm.
variable "min_instances" {
  type    = number
  default = 1
}

# Zero: the runtime proxy stops when idle (principal, 2026-11-10); the worker wakes it
# when it launches a gateway job, minutes before the agent's first call.
variable "runtime_min_instances" {
  type    = number
  default = 0
}

variable "max_instances" {
  type    = number
  default = 20
}

variable "sql_tier" {
  type    = string
  default = "db-f1-micro"
}

# One call-records pull subscription per deployment name (the worker's `Settings.deployment`), as in
# infra/gcpbatch's event_deployments. Production runs as `prod`.
variable "event_deployments" {
  type    = set(string)
  default = ["prod"]
  validation {
    condition     = alltrue([for d in var.event_deployments : can(regex("^[a-z][a-z0-9-]*$", d))])
    error_message = "event_deployments must be lowercase deployment names (letters, digits, hyphens)."
  }
}

# Who pulls call-record notices: the worker's account, from infra/gcpbatch.
variable "call_record_subscriber_members" {
  type    = list(string)
  default = []
}
