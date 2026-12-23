terraform {
  required_version = "= 1.16.4"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }
  # Deploy passes the bucket, <project_id>-tfstate, so the state stays in the app's project.
  backend "gcs" {
    prefix = "sandboxes"
  }
}

provider "google" {
  project = var.sandbox_project_id
  region  = var.region
}
