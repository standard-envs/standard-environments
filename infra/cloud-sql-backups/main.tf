locals {
  source_instances = toset(["ge-dev-pg", "ge-litellm-poc-pg", "ge-refinement-pg"])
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
        lower(var.backup_reader_member) != lower("serviceAccount:${instance.service_account_email_address}")
      ])
      error_message = "A source SQL instance account cannot also read the backup bucket."
    }
  }
}

# Non-parallel exports need only object create, even if instances share an account.
resource "google_storage_bucket_iam_member" "exporter" {
  for_each = toset([for instance in data.google_sql_database_instance.source : instance.service_account_email_address])
  bucket   = google_storage_bucket.exports.name
  role     = "roles/storage.objectCreator"
  member   = "serviceAccount:${each.value}"
}

# Use the existing trusted Cloud SQL operator; this root grants no source-project IAM.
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
