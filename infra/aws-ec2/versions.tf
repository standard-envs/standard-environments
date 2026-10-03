terraform {
  required_version = "= 1.16.4"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.10.0"
    }
    google = {
      source  = "hashicorp/google"
      version = "= 7.33.0"
    }
  }

  # State lives beside the GCP estates; `terraform init -backend-config=backend.hcl`.
  backend "gcs" {
    prefix = "aws-ec2"
  }
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account_id]
  default_tags {
    tags = { "ge:estate" = "ec2" }
  }
}

provider "google" {
  project = var.project_id
}
