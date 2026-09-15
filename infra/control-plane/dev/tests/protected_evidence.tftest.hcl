mock_provider "google" {}

run "protected_evidence_is_control_plane_only" {
  command = plan
  assert {
    condition     = google_storage_bucket.protected_cli_evidence.uniform_bucket_level_access && google_storage_bucket.protected_cli_evidence.public_access_prevention == "enforced" && !google_storage_bucket.protected_cli_evidence.force_destroy
    error_message = "Protected originals require enforced private bucket access and durable retention."
  }
  assert {
    condition     = jsondecode(google_storage_bucket_iam_policy.protected_cli_evidence.policy_data).bindings == [{ role = "roles/storage.objectAdmin", members = ["serviceAccount:${module.ge_database.runtime_service_account}"] }]
    error_message = "Only API runtime identity may read protected originals; Batch identities receive no grant."
  }
}
