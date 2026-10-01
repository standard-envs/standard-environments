terraform {
  required_version = "= 1.16.4"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "= 3.7.2"
    }
  }
  # Same bucket as infra/gcpbatch: `terraform init -backend-config=bucket=<project>-tfstate`.
  backend "gcs" {
    prefix = "litellm"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}
