locals {
  required_apis = toset([
    "bigquery.googleapis.com",
    "cloudbilling.googleapis.com",
    "clouderrorreporting.googleapis.com",
    "cloudkms.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "iap.googleapis.com",
    "cloudscheduler.googleapis.com",
    "monitoring.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "storage.googleapis.com",
    "sts.googleapis.com",
  ])
}

resource "google_project_service" "required" {
  for_each           = local.required_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# PR 525 review: the vault's and the main VM's APIs became rows above. Their old
# addresses are moved or forgotten, never destroyed.
moved {
  from = google_project_service.vault
  to   = google_project_service.required["cloudkms.googleapis.com"]
}

moved {
  from = google_project_service.main_vm["monitoring.googleapis.com"]
  to   = google_project_service.required["monitoring.googleapis.com"]
}

removed {
  from = google_project_service.main_vm
  lifecycle {
    destroy = false
  }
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
  logical_decoding_enabled     = var.zero_enabled
  private_network              = google_compute_network.app.id

  depends_on = [google_project_service.required, google_service_networking_connection.app]
}

# Where every alert in this root emails; the address is in dev.auto.tfvars.
# Keyed by a fixed name, so a new address edits the channel instead of replacing it under its policies.
resource "google_monitoring_notification_channel" "alerts" {
  for_each     = var.alert_email != null ? { primary = var.alert_email } : {}
  display_name = "GE dev alerts"
  type         = "email"
  labels = {
    email_address = each.value
  }
  depends_on = [google_project_service.required]
}

moved {
  from = google_monitoring_notification_channel.alerts["davidbzyk@gmail.com"]
  to   = google_monitoring_notification_channel.alerts["primary"]
}
