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
  default     = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/catalog-sync@sha256:617a6187b570c09f0851b818a12bc1f7164b1c1966418c20e55bb21a7436b64a"
  validation {
    condition     = can(regex("@sha256:[0-9a-f]{64}$", var.catalog_sync_image))
    error_message = "catalog_sync_image must be digest-pinned."
  }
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
