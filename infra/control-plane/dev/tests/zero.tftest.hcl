mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

run "zero_disabled_contract" {
  command = plan
  variables {
    zero_enabled = false
  }
  assert {
    condition     = !module.ge_database.logical_decoding_enabled && module.ge_database.connector_enforcement == "REQUIRED"
    error_message = "The default must preserve connector enforcement and leave logical decoding disabled."
  }
  assert {
    condition     = length(google_compute_instance.zero) == 0
    error_message = "The Zero pilot must require explicit enablement."
  }
  assert {
    condition     = alltrue([for vm in values(google_compute_instance.main_vm) : vm.metadata["ge-zero-instance"] == "" && vm.metadata["ge-zero-zone"] == ""])
    error_message = "With Zero off the main VM names no Zero VM, so Deploy releases the web alone."
  }
}

run "zero_needs_the_owned_release_bucket" {
  command = plan
  variables {
    zero_enabled    = true
    main_vm_enabled = false
    zero_image      = "us-east1-docker.pkg.dev/test/ge/zero@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  expect_failures = [google_compute_instance.zero]
}

run "zero_pilot_contract" {
  command = plan
  variables {
    zero_enabled    = true
    main_vm_enabled = true
    zero_image      = "us-east1-docker.pkg.dev/test/ge/zero@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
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
  assert {
    condition     = toset(keys(google_monitoring_alert_policy.zero_storage)) == toset(["database_wal"])
    error_message = "The pilot keeps only the WAL alert; storage autoresize covers disk utilization."
  }
  assert {
    condition     = google_monitoring_alert_policy.zero_storage["database_wal"].conditions[0].condition_threshold[0].threshold_value == 3221225472
    error_message = "The WAL alert must sit at 3 GiB, above the 1504 MB max_wal_size that checkpoints keep by design."
  }
  assert {
    condition     = strcontains(google_monitoring_alert_policy.zero_storage["database_wal"].conditions[0].condition_threshold[0].filter, "metric.labels.data_type = \"Wal\"")
    error_message = "The WAL condition must use the verified live Cloud SQL metric label."
  }
  assert {
    condition     = alltrue([for policy in values(google_monitoring_alert_policy.zero_storage) : policy.conditions[0].condition_threshold[0].duration == "300s"])
    error_message = "The storage alert must require five continuous minutes above its threshold."
  }
  assert {
    condition     = google_monitoring_alert_policy.zero_storage["database_wal"].conditions[0].condition_threshold[0].filter == "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:ge-dev-pg\" AND metric.type = \"cloudsql.googleapis.com/database/disk/bytes_used_by_data_type\" AND metric.labels.data_type = \"Wal\""
    error_message = "WAL monitoring must target only this project's GE database and its verified WAL series."
  }
  assert {
    condition     = google_storage_bucket_iam_member.zero_reads_release["ge-dev-zero"].role == "roles/storage.objectViewer" && strcontains(google_storage_bucket_iam_member.zero_reads_release["ge-dev-zero"].condition[0].expression, "/objects/zero.json")
    error_message = "The Zero VM may read only the release bucket's zero.json."
  }
  assert {
    condition     = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-release-bucket"] == "${var.project_id}-main-vm-release" && google_compute_instance.zero["ge-dev-zero"].metadata["enable-guest-attributes"] == "TRUE"
    error_message = "The Zero VM's agent needs the release bucket, and startup.sh reports ge/startup-hash as a guest attribute."
  }
  assert {
    condition = google_compute_instance.zero["ge-dev-zero"].metadata["ge-startup-hash"] == sha256(jsonencode({
      ge-zero-env-secret     = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-env-secret"]
      ge-zero-registry       = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-registry"]
      ge-zero-release-bucket = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-release-bucket"]
      ge-zero-release        = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-release"]
      ge-zero-start          = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-start"]
      ge-zero-compose        = google_compute_instance.zero["ge-dev-zero"].metadata["ge-zero-compose"]
      startup-script         = google_compute_instance.zero["ge-dev-zero"].metadata["startup-script"]
    }))
    error_message = "Zero VM ge-startup-hash must hash every boot-read metadata key so Deploy reruns startup on change."
  }
  assert {
    condition     = google_compute_instance.main_vm["ge-dev-main"].metadata["ge-zero-instance"] == "ge-dev-zero" && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-zero-zone"] == "us-east1-b"
    error_message = "Deploy finds the Zero VM it waits on in the main VM's metadata."
  }
  assert {
    condition = (
      google_compute_instance_iam_member.deployer_reads_zero["ge-dev-zero"].instance_name == "ge-dev-zero"
      && google_compute_instance_iam_member.deployer_reads_zero["ge-dev-zero"].zone == "us-east1-b"
      && google_compute_instance_iam_member.operator_reads_zero_report["ge-dev-zero"].instance_name == "ge-dev-zero"
      && google_compute_instance_iam_member.operator_reads_zero_report["ge-dev-zero"].member == var.operator_impersonator_member
    )
    error_message = "Deploy reads where the Zero VM's reports arrive, and the operator releasing by hand reads the VM it stops."
  }
}
