terraform {
  required_version = "= 1.16.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }

  # The bucket is created by infra/gcpbatch/bootstrap.
  backend "gcs" {
    prefix = "control-plane/dev"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
