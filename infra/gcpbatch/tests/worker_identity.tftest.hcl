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

# The worker mints each plugin run's secret; it may touch no other secret than its own run and conversation kinds.
# The whole condition is compared, so a broader one that still names the prefix fails.
run "the_worker_manages_only_job_plugin_and_conversation_secrets" {
  command = plan

  override_data {
    target = data.google_project.this
    values = { number = "123" }
  }

  assert {
    condition = (
      google_project_iam_member.worker_plugin_secrets.condition[0].expression == "resource.name.startsWith(\"projects/123/secrets/ge-plugin-\") || resource.name.startsWith(\"projects/123/secrets/ge-task-qa-\")"
      && google_project_iam_member.worker_job_secrets.condition[0].expression == "resource.name.startsWith(\"projects/123/secrets/ge-job-\")"
    )
    error_message = "secretmanager.admin for the worker stays conditioned on exactly the ge-job-, ge-plugin- and ge-task-qa- prefixes."
  }
}
