# Alert triage's trusted step (`packages/plugins/alert-triage/src/step`) runs inside the plugin-run job as the
# job's own account, outside every sandbox. It reads the GitHub App, both Gmail secrets and the Slack bot token,
# and mints one-hour tokens of a read-only account for the sandboxed triage role, which never holds the job's own.
# Terraform is applied after the merge, never from a lane. The secrets are created outside Terraform.

variable "alert_triage_secrets" {
  description = "The secrets alert triage's step reads as the plugin-run job's account."
  type        = list(string)
  default = [
    "alert-triage-github-app",
    "alert-triage-gmail-oauth-client",
    "alert-triage-gmail-refresh-token",
    "alert-triage-slack-bot-token",
    # The executor's and fixer's GitHub sign-in (Settings › Plugins › Sign in to GitHub).
    "alert-triage-github-oauth-token",
  ]
}

resource "google_secret_manager_secret_iam_member" "plugin_run_reads_alert_triage_secrets" {
  for_each  = toset(var.alert_triage_secrets)
  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = local.plugin_run_member
}

# The triage role reads Cloud Monitoring, Logging and the project's IAM policy with this account's
# token, not the job's; security reviewer reads policies and changes none.
resource "google_service_account" "alert_triage_reader" {
  account_id   = "alert-triage-reader"
  display_name = "Alert triage read-only"
}

resource "google_project_iam_member" "alert_triage_reader_reads" {
  for_each = toset(["roles/monitoring.viewer", "roles/logging.viewer", "roles/browser"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.alert_triage_reader.email}"
}

resource "google_service_account_iam_member" "plugin_run_mints_alert_triage_reader" {
  service_account_id = google_service_account.alert_triage_reader.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.plugin_run_member
}
