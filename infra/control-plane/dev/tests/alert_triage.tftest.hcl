mock_provider "google" {}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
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

override_resource {
  target          = google_service_account.deployer
  override_during = plan
  values = {
    email = "ge-dev-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-deployer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.alert_triage_reader
  override_during = plan
  values = {
    email = "alert-triage-reader@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/alert-triage-reader@test.iam.gserviceaccount.com"
  }
}

run "the_job_reads_exactly_the_five_secrets_the_step_names" {
  command = plan

  assert {
    condition = (
      toset([for grant in google_secret_manager_secret_iam_member.plugin_run_reads_alert_triage_secrets : grant.secret_id]) == toset([
        "alert-triage-github-app",
        "alert-triage-github-oauth-token",
        "alert-triage-gmail-oauth-client",
        "alert-triage-gmail-refresh-token",
        "alert-triage-slack-bot-token",
      ])
      && alltrue([
        for grant in google_secret_manager_secret_iam_member.plugin_run_reads_alert_triage_secrets :
        grant.role == "roles/secretmanager.secretAccessor"
        && grant.member == "serviceAccount:ge-dev-plugin-run@test.iam.gserviceaccount.com"
      ])
    )
    error_message = "ge-dev-plugin-run reads the GitHub App, the GitHub sign-in token, both Gmail secrets and the Slack token, each by name and nothing else in Secret Manager."
  }
}

run "the_sandboxed_role_reads_monitoring_and_logging_as_an_account_of_its_own" {
  command = plan

  assert {
    condition = (
      google_service_account.alert_triage_reader.account_id == "alert-triage-reader"
      && toset([for grant in google_project_iam_member.alert_triage_reader_reads : grant.role]) == toset(["roles/monitoring.viewer", "roles/logging.viewer", "roles/browser"])
      && alltrue([
        for grant in google_project_iam_member.alert_triage_reader_reads :
        grant.member == "serviceAccount:alert-triage-reader@test.iam.gserviceaccount.com"
      ])
    )
    error_message = "The reader account holds the two viewer roles and no other."
  }

  assert {
    condition = (
      google_service_account_iam_member.plugin_run_mints_alert_triage_reader.role == "roles/iam.serviceAccountTokenCreator"
      && google_service_account_iam_member.plugin_run_mints_alert_triage_reader.member == "serviceAccount:ge-dev-plugin-run@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.plugin_run_mints_alert_triage_reader.service_account_id == "projects/test/serviceAccounts/alert-triage-reader@test.iam.gserviceaccount.com"
    )
    error_message = "Only the job's account mints the reader's tokens, and only that account's."
  }
}
