locals {
  required_apis = toset([
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "iap.googleapis.com",
    "secretmanager.googleapis.com",
    "sqladmin.googleapis.com",
    "sts.googleapis.com",
  ])
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

module "ge_database" {
  source = "../modules/cloud-sql"

  project_id                   = var.project_id
  region                       = var.region
  environment_name             = "dev"
  database_name                = "ge"
  database_collation           = var.database_collation
  database_version             = "POSTGRES_18"
  tier                         = var.tier
  disk_size_gb                 = var.disk_size_gb
  availability_type            = "ZONAL"
  backup_start_time            = var.backup_start_time
  operator_impersonator_member = var.operator_impersonator_member

  depends_on = [google_project_service.required]
}
