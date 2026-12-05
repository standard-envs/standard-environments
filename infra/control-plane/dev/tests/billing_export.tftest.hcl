mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
  }
}

override_resource {
  target          = module.ge_database.google_service_account.runtime
  override_during = plan
  values = {
    email = "ge-dev-runtime@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-runtime@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.plugin_run
  override_during = plan
  values = {
    email = "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-plugin-run@test.iam.gserviceaccount.com"
  }
}

run "the_billing_export_has_a_kept_dataset_to_land_in" {
  command = plan

  assert {
    condition = (
      google_bigquery_dataset.billing_export.dataset_id == "billing_export"
      && google_bigquery_dataset.billing_export.location == "US"
      && !google_bigquery_dataset.billing_export.delete_contents_on_destroy
    )
    error_message = "Billing export lands in billing_export (US), and a destroy never drops its tables."
  }

  assert {
    condition     = google_bigquery_dataset.billing_export.deletion_policy == "PREVENT"
    error_message = "The deletion guard lives in state, so removing the block cannot delete the dataset."
  }

  assert {
    condition = (
      length([for a in google_bigquery_dataset.billing_export.access : a if contains(["projectReaders", "projectWriters"], a.special_group)]) == 0
      && length([for a in google_bigquery_dataset.billing_export.access : a if a.user_by_email == "billing-export-bigquery@system.gserviceaccount.com" && a.role == "OWNER"]) == 1
      && length([for a in google_bigquery_dataset.billing_export.access : a if a.special_group == "projectOwners" && a.role == "OWNER"]) == 1
    )
    error_message = "Only project owners and the Cloud Billing export account (an owner, as Google grants it) can reach the dataset, never basic Viewer or Editor."
  }

  assert {
    condition = (
      length([for a in google_bigquery_dataset.billing_export.access : a if a.user_by_email == "ge-dev-runtime@test.iam.gserviceaccount.com" && a.role == "READER"]) == 1
      && google_project_iam_member.main_vm_bigquery_jobs["ge-dev-main"].role == "roles/bigquery.jobUser"
      && google_project_iam_member.main_vm_bigquery_jobs["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
    )
    error_message = "The main VM's runtime account reads the dataset and runs query jobs for the billing sync, and nothing more."
  }

  assert {
    condition     = contains(keys(google_project_service.required), "bigquery.googleapis.com")
    error_message = "The BigQuery API is one of the project's managed APIs."
  }
}
