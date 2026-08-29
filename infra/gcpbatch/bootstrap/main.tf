# One-time: the GCS bucket that holds Terraform state for infra/gcpbatch.
# Apply with local state, then never touch again. Bucket name is derived from
# the project so two projects never share state.

terraform {
  required_version = "= 1.16.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }
}

variable "project_id" { type = string }
variable "region" {
  type    = string
  default = "us-east1"
}

provider "google" {
  project = var.project_id
  region  = var.region
}

resource "google_storage_bucket" "tfstate" {
  name                        = "${var.project_id}-tfstate"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning { enabled = true }
  lifecycle { prevent_destroy = true }
}

output "state_bucket" { value = google_storage_bucket.tfstate.name }
