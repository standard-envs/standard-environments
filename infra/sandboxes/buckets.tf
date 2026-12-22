# What a sandbox saved. A VM gets signed URLs into it, never a role on it.

resource "google_storage_bucket" "outputs" {
  project                     = var.project_id
  name                        = "${var.project_id}-sandbox-outputs"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  depends_on                  = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "launcher_outputs" {
  bucket = google_storage_bucket.outputs.name
  role   = "roles/storage.objectAdmin"
  member = local.launcher_member
}
