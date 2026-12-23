# What a sandbox saved. A VM gets signed URLs into it, never a role on it.

resource "google_storage_bucket" "outputs" {
  project                     = var.project_id
  name                        = "${var.project_id}-sandbox-outputs"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  depends_on                  = [google_project_service.apis]

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_storage_bucket_iam_member" "launcher_outputs" {
  bucket = google_storage_bucket.outputs.name
  role   = "roles/storage.objectAdmin"
  member = local.launcher_member
}

# App keys a sandbox may use, apart from the vault the worker cleanup sweeps.
# A revoked or replaced secret must leave no old generation or soft-deleted copy.

resource "google_storage_bucket" "sandbox_secrets" {
  project                     = var.project_id
  name                        = "${var.project_id}-sandbox-secrets"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  depends_on                  = [google_project_service.apis]

  versioning {
    enabled = false
  }
  soft_delete_policy {
    retention_duration_seconds = 0
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_storage_bucket_iam_member" "api_sandbox_secrets" {
  bucket = google_storage_bucket.sandbox_secrets.name
  role   = "roles/storage.objectAdmin"
  member = local.api_member
}
