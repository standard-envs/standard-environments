terraform {
  required_version = "= 1.16.4"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }

  # Dave supplies an independently owned administrative state bucket.
  backend "gcs" {
    prefix = "cloud-sql-backups"
  }
}

provider "google" {
  project = var.backup_project_id
}
