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

override_resource {
  target          = google_service_account.alert_triage_resolver
  override_during = plan
  values = {
    email = "alert-triage-resolver@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/alert-triage-resolver@test.iam.gserviceaccount.com"
  }
}

# Review (bot, 2026-11-14), not changed: `test` is not the plan's project, so a binding whose role is
# built from the project id or names another project already fails here (shown with a mutant, 45 of 46).
# Only a binding that spells out this mock value would pass, and that holds for any mock value.
override_resource {
  target          = google_project_iam_custom_role.alert_triage_resolver
  override_during = plan
  values = {
    id = "projects/test/roles/geAlertTriageErrorResolver"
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
      && toset([for grant in google_project_iam_member.alert_triage_reader_reads : grant.role]) == toset(["roles/monitoring.viewer", "roles/logging.viewer", "roles/errorreporting.viewer", "roles/browser"])
      && alltrue([
        for grant in google_project_iam_member.alert_triage_reader_reads :
        grant.member == "serviceAccount:alert-triage-reader@test.iam.gserviceaccount.com"
      ])
    )
    error_message = "The reader account holds exactly the expected four roles."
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

run "resolving_an_error_group_is_an_account_and_a_role_of_its_own" {
  command = plan

  assert {
    condition = (
      google_service_account.alert_triage_resolver.account_id == "alert-triage-resolver"
      && google_project_iam_custom_role.alert_triage_resolver.project == var.project_id
      && google_project_iam_member.alert_triage_resolver_resolves.project == var.project_id
      && google_project_service.required["clouderrorreporting.googleapis.com"].service == "clouderrorreporting.googleapis.com"
      && toset(google_project_iam_custom_role.alert_triage_resolver.permissions) == toset(["errorreporting.applications.list", "errorreporting.groupMetadata.get", "errorreporting.groupMetadata.update"])
      && google_project_iam_member.alert_triage_resolver_resolves.role == "projects/test/roles/geAlertTriageErrorResolver"
      && google_project_iam_member.alert_triage_resolver_resolves.member == "serviceAccount:alert-triage-resolver@test.iam.gserviceaccount.com"
    )
    error_message = "The resolver reads and updates an error group in this project and nothing else, and the API is a registry row."
  }

  assert {
    condition = (
      google_service_account_iam_member.plugin_run_mints_alert_triage_resolver.role == "roles/iam.serviceAccountTokenCreator"
      && google_service_account_iam_member.plugin_run_mints_alert_triage_resolver.member == "serviceAccount:ge-dev-plugin-run@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.plugin_run_mints_alert_triage_resolver.service_account_id == "projects/test/serviceAccounts/alert-triage-resolver@test.iam.gserviceaccount.com"
    )
    error_message = "Only the job's account mints the resolver's tokens, and only that account's."
  }

  assert {
    condition = (
      length(google_secret_manager_secret_iam_member.deployer_reads_alert_triage_oauth) == length(google_service_account.deployer)
      && alltrue([
        for grant in google_secret_manager_secret_iam_member.deployer_reads_alert_triage_oauth :
        grant.secret_id == "alert-triage-github-oauth-token"
        && grant.role == "roles/secretmanager.secretAccessor"
        && startswith(grant.member, "serviceAccount:ge-dev-deployer@")
      ])
    )
    error_message = "Each deployer reads the plugin's GitHub sign-in identity, and nothing else about it."
  }

  assert {
    condition = (
      alltrue([
        for grant in google_service_account_iam_member.deployer_mints_alert_triage_resolver :
        grant.role == "roles/iam.serviceAccountTokenCreator"
        && grant.member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
      ])
    )
    error_message = "The Deploy workflow's deployer mints the resolver token for the post-release step."
  }
}
