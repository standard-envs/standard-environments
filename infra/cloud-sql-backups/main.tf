locals {
  source_instances = toset(["ge-dev-pg", "ge-litellm-poc-pg"])
}

data "google_sql_database_instance" "source" {
  for_each = local.source_instances
  project  = var.source_project_id
  name     = each.key
}

resource "google_storage_bucket" "exports" {
  project                     = var.backup_project_id
  name                        = var.bucket_name
  location                    = var.location
  storage_class               = var.storage_class
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  soft_delete_policy {
    retention_duration_seconds = var.soft_delete_seconds
  }

  lifecycle {
    prevent_destroy = true

    precondition {
      condition = alltrue([
        for instance in data.google_sql_database_instance.source :
        var.backup_reader_member != "serviceAccount:${instance.service_account_email_address}"
      ])
      error_message = "A source SQL instance account cannot also read the backup bucket."
    }
  }
}

# Non-parallel exports need only object create, even if both instances share an account.
resource "google_storage_bucket_iam_member" "exporter" {
  for_each = toset([for instance in data.google_sql_database_instance.source : instance.service_account_email_address])
  bucket   = google_storage_bucket.exports.name
  role     = "roles/storage.objectCreator"
  member   = "serviceAccount:${each.value}"
}

resource "google_project_iam_custom_role" "export_initiator" {
  project     = var.source_project_id
  role_id     = "cloudSqlBackupExport"
  title       = "Cloud SQL backup export initiator"
  permissions = ["cloudsql.instances.get", "cloudsql.instances.export"]
}

resource "google_project_iam_member" "export_initiator" {
  project = var.source_project_id
  role    = google_project_iam_custom_role.export_initiator.name
  member  = var.export_initiator_member

  condition {
    title = "OnlyBackupSourceInstances"
    expression = "resource.type == 'sqladmin.googleapis.com/Instance' && (${join(" || ", [
      for instance in sort(tolist(local.source_instances)) :
      "resource.name == 'projects/${var.source_project_id}/instances/${instance}'"
    ])})"
  }
}

resource "google_storage_bucket_iam_member" "reader" {
  for_each = toset(["roles/storage.bucketViewer", "roles/storage.objectViewer"])
  bucket   = google_storage_bucket.exports.name
  role     = each.key
  member   = var.backup_reader_member
}

# The reader checks that the bucket's immutable project number matches the destination.
resource "google_project_iam_custom_role" "reader_project" {
  project     = var.backup_project_id
  role_id     = "cloudSqlBackupProjectMetadata"
  title       = "Backup project metadata reader"
  permissions = ["resourcemanager.projects.get"]
}

resource "google_project_iam_member" "reader_project" {
  project = var.backup_project_id
  role    = google_project_iam_custom_role.reader_project.name
  member  = var.backup_reader_member
}
