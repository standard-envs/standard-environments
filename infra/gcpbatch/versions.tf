terraform {
  required_version = "= 1.16.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }
  # Bucket created by ./bootstrap. `terraform init -backend-config=bucket=<project>-tfstate`.
  backend "gcs" {
    prefix = "gcpbatch"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
