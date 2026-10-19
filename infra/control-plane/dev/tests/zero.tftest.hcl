mock_provider "google" {}

run "zero_default_off" {
  command = plan
  assert {
    condition     = !module.ge_database.logical_decoding_enabled && module.ge_database.connector_enforcement == "REQUIRED"
    error_message = "The default must preserve connector enforcement and leave logical decoding disabled."
  }
  assert {
    condition     = length(google_compute_instance.zero) == 0
    error_message = "The Zero pilot must require explicit enablement."
  }
}

run "zero_pilot_contract" {
  command = plan
  variables {
    zero_enabled = true
    zero_image   = "us-east1-docker.pkg.dev/test/ge/zero@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  assert {
    condition     = module.ge_database.logical_decoding_enabled && module.ge_database.connector_enforcement == "REQUIRED"
    error_message = "Zero must enable logical decoding without weakening the connector policy."
  }
  assert {
    condition     = google_compute_instance.zero["ge-dev-zero"].machine_type == "e2-standard-2"
    error_message = "The pilot must use its approved VM size."
  }
  assert {
    condition     = google_compute_instance.zero["ge-dev-zero"].zone == "us-east1-b"
    error_message = "The pilot must stay in us-east1."
  }
  assert {
    condition     = google_compute_disk.zero_data["ge-dev-zero"].type == "pd-ssd" && google_compute_disk.zero_data["ge-dev-zero"].size == 50
    error_message = "The SQLite replica needs the bounded 50 GiB SSD."
  }
  assert {
    condition     = google_sql_user.zero["ge-dev-zero"].type == "CLOUD_IAM_SERVICE_ACCOUNT"
    error_message = "Zero must authenticate to Cloud SQL using its own IAM identity."
  }
  assert {
    condition     = toset(keys(google_project_iam_member.zero)) == toset(["roles/cloudsql.client", "roles/cloudsql.instanceUser", "roles/logging.logWriter"])
    error_message = "Zero must not inherit the control-plane runtime's credentials or storage roles."
  }
}
