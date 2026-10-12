mock_provider "google" {}

# The worker is impersonated, never keyed, and impersonation calls the IAM Credentials
# API: this root enables it itself, so applying it alone leaves the lane usable.
run "the_keyless_worker_has_the_iam_credentials_api" {
  command = plan

  assert {
    condition     = contains(keys(google_project_service.apis), "iamcredentials.googleapis.com")
    error_message = "Impersonating the Batch worker needs iamcredentials.googleapis.com enabled by this root."
  }
}

# The worker mints each plugin run's secret; it may touch no other secret than its own two kinds.
run "the_worker_manages_only_job_and_plugin_secrets" {
  command = plan

  assert {
    condition = (
      strcontains(google_project_iam_member.worker_plugin_secrets.condition[0].expression, "/secrets/ge-plugin-\")")
      && strcontains(google_project_iam_member.worker_job_secrets.condition[0].expression, "/secrets/ge-job-\")")
    )
    error_message = "secretmanager.admin for the worker stays conditioned on the ge-job- and ge-plugin- prefixes."
  }
}
