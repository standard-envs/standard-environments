mock_provider "google" {}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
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
    condition     = contains(keys(google_project_service.required), "bigquery.googleapis.com")
    error_message = "The BigQuery API is one of the project's managed APIs."
  }
}
