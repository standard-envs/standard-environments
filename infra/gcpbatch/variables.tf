variable "project_id" { type = string }

variable "region" {
  type    = string
  default = "us-east1"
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

# CIDR for the private subnet Batch VMs live in.
variable "subnet_cidr" {
  type    = string
  default = "10.121.0.0/20"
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

# One baked boot image (and so one instance template) per dataset. Key = the
# task org; value = the `scripts/bake_batch_boot_image.py --family` name.
variable "datasets" {
  type = map(object({
    boot_image_family  = string
    boot_image_project = optional(string)
    machine_type       = optional(string)
    boot_disk_gb       = optional(number)
  }))
  default = {}
}
