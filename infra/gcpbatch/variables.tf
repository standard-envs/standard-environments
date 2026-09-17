variable "project_id" { type = string }

# Home region for the registry, staging bucket, and the legacy `subnetwork`
# output. Must be a key of `regions`.
variable "region" {
  type    = string
  default = "us-east1"
}

# Every candidate region gets a private subnet, router, and Cloud NAT (R26).
# Default is the home region only; add regions here together with the matching
# GE_GCPBATCH__PLACEMENTS entries (README "Regions" lists the nine-region map).
variable "regions" {
  type = map(object({
    subnet_cidr = string
  }))
  default = {
    us-east1 = { subnet_cidr = "10.121.0.0/20" }
  }
  validation {
    condition     = contains(keys(var.regions), var.region)
    error_message = "regions must include var.region (home of the registry, bucket, and legacy subnetwork output)."
  }
  validation {
    condition     = alltrue([for r in var.regions : can(cidrhost(r.subnet_cidr, 0))])
    error_message = "Every regions[*].subnet_cidr must be a valid IPv4 CIDR."
  }
  validation {
    condition     = length(distinct([for r in var.regions : r.subnet_cidr])) == length(var.regions)
    error_message = "regions[*].subnet_cidr values must be distinct."
  }
  # Pairwise IPv4 range check (start/size as integers) so partially overlapping,
  # not just identical, CIDRs are rejected before apply.
  validation {
    condition = alltrue([
      for pair in setproduct(
        [
          for k, r in var.regions : {
            key   = k
            start = tonumber(split(".", cidrhost(r.subnet_cidr, 0))[0]) * 16777216 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[1]) * 65536 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[2]) * 256 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[3])
            size  = pow(2, 32 - tonumber(split("/", r.subnet_cidr)[1]))
          }
        ],
        [
          for k, r in var.regions : {
            key   = k
            start = tonumber(split(".", cidrhost(r.subnet_cidr, 0))[0]) * 16777216 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[1]) * 65536 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[2]) * 256 + tonumber(split(".", cidrhost(r.subnet_cidr, 0))[3])
            size  = pow(2, 32 - tonumber(split("/", r.subnet_cidr)[1]))
          }
        ]
        ) : (
        pair[0].key == pair[1].key ||
        pair[0].start + pair[0].size <= pair[1].start ||
        pair[1].start + pair[1].size <= pair[0].start
      )
    ])
    error_message = "regions[*].subnet_cidr ranges must not overlap, even partially."
  }
}

# Per dataset variation. Override in a *.auto.tfvars; the runtime only ever
# consumes the output names, never these values.
variable "machine_type" {
  type    = string
  default = "e2-standard-4"
}

variable "boot_disk_gb" {
  type    = number
  default = 100
}

variable "artifact_retention_days" {
  type    = number
  default = 14
}

variable "environment_name" {
  type    = string
  default = "poc"
}

# Boot image for Batch VMs, one baked family per dataset (`ge-batch-<dataset>`,
# see README). Default is Google's stock Batch image with an empty Docker cache.
variable "boot_image_family" {
  type    = string
  default = "batch-debian-12-official"
}

variable "boot_image_project" {
  type    = string
  default = "batch-custom-image"
}

# One baked boot image family per dataset. Key = the task org; value = the
# `scripts/bake_batch_boot_image.py --family` name. Sizing is a runtime setting.
variable "datasets" {
  type = map(object({
    boot_image_family  = string
    boot_image_project = optional(string)
  }))
  default = {}
}

# 426: identifies the repository the runner-image publish workflow's OIDC
# token is scoped to (github_runner_image_publish.tf).
variable "github_repository" {
  description = "Repository allowed to publish the runner image via CI."
  type        = string

  validation {
    condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must be an owner/repository slug."
  }
}

variable "github_repository_id" {
  description = "Immutable GitHub repository ID allowed to publish the runner image."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_id))
    error_message = "github_repository_id must be numeric."
  }
}

variable "github_repository_owner_id" {
  description = "Immutable GitHub repository owner ID allowed to publish the runner image."
  type        = string

  validation {
    condition     = can(regex("^[0-9]+$", var.github_repository_owner_id))
    error_message = "github_repository_owner_id must be numeric."
  }
}
