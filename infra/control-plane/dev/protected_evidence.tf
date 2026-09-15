# Protected CLI originals are control-plane evidence, never task CAS or Batch
# staging. The authoritative bucket policy grants only the API runtime identity.
# Operators may impersonate that separately authorized identity; do not grant
# runner/worker accounts or project-wide storage viewers access to this bucket.
resource "google_storage_bucket" "protected_cli_evidence" {
  name                        = "${var.project_id}-protected-cli-evidence"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  versioning { enabled = true }
  lifecycle { prevent_destroy = true }
}

resource "google_storage_bucket_iam_policy" "protected_cli_evidence" {
  bucket = google_storage_bucket.protected_cli_evidence.name
  policy_data = jsonencode({
    bindings = [{
      role    = "roles/storage.objectAdmin"
      members = ["serviceAccount:${module.ge_database.runtime_service_account}"]
    }]
  })
}

output "protected_cli_evidence_bucket" {
  description = "GE_API_PROTECTED_EVIDENCE_STORAGE__BUCKET; not GE_STORAGE__BUCKET."
  value       = google_storage_bucket.protected_cli_evidence.name
}
