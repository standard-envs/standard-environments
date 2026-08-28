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
