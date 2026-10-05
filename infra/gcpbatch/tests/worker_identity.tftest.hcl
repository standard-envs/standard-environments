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
