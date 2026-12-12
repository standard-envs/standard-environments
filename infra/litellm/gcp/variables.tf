variable "project_id" { type = string }

variable "region" {
  type    = string
  default = "us-east1"
}

variable "environment_name" {
  type    = string
  default = "poc"
}

# Built from litellm proxy source sha256:da9f0eb95ca32e98d123b3ad9c1eb293c3bc1f82d9a75d1782b74210c199e8c9
# Built by scripts/build_litellm_proxy_image.py on the mirrored litellm-database:v1.109.0 (STA-382, F-litellm-pydantic-cves).
variable "litellm_image" {
  type    = string
  default = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/litellm-proxy@sha256:bead697e008c015b1020ac87eed979e619d58daeb198cd0816bd0ca1cb98aec0"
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

# Built from facade source sha256:9bea19603a9c881850a7c656e5ade1d0c5dedf24ec500d417c2c3913108f910d
# Built by scripts/build_gateway_runtime_image.py; verified by cli/tests/test_gateway_runtime_pin.py.
variable "runtime_proxy_image" {
  description = "Digest-pinned public inference facade image."
  type        = string
  # Review 2026-11-17: the pin test checks only the source sha above, because builds are not
  # reproducible. A re-pin checks the digest by hand: both values come from one build run,
  # and `gcloud artifacts docker images describe` must find the digest in the registry.
  default = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/gateway-runtime@sha256:3ca891af52fee282823b8a785ee0dad481860e376415b8f4e1b826da3ef72b59"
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
