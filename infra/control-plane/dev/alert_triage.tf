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

# The triage role reads Cloud Monitoring, Logging, Error Reporting and the project's IAM policy with
# this account's token, not the job's; security reviewer reads policies and changes none.
resource "google_service_account" "alert_triage_reader" {
  account_id   = "alert-triage-reader"
  display_name = "Alert triage read-only"
}

resource "google_project_iam_member" "alert_triage_reader_reads" {
  for_each = toset([
    "roles/monitoring.viewer",
    "roles/logging.viewer",
    "roles/errorreporting.viewer",
    "roles/browser",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.alert_triage_reader.email}"
}

resource "google_service_account_iam_member" "plugin_run_mints_alert_triage_reader" {
  service_account_id = google_service_account.alert_triage_reader.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.plugin_run_member
}

# Marking an Error Reporting group resolved is a write, so it has an account and a role of its own. The role
# updates a whole group (status, muting, issue links); `roles/errorreporting.user` also deletes error events.
resource "google_service_account" "alert_triage_resolver" {
  account_id   = "alert-triage-resolver"
  display_name = "Alert triage resolves error groups"
}

resource "google_project_iam_custom_role" "alert_triage_resolver" {
  project = var.project_id
  role_id = "geAlertTriageErrorResolver"
  title   = "GE alert triage error group resolver"
  # What Google's IAM table for Error Reporting names for `groups.get` and `groups.update`.
  permissions = [
    "errorreporting.applications.list",
    "errorreporting.groupMetadata.get",
    "errorreporting.groupMetadata.update",
  ]
  depends_on = [google_project_service.required]
}

resource "google_project_iam_member" "alert_triage_resolver_resolves" {
  project = var.project_id
  role    = google_project_iam_custom_role.alert_triage_resolver.id
  member  = "serviceAccount:${google_service_account.alert_triage_resolver.email}"
}

# Review (headless, 2026-11-14), not changed: granted before any code mints this token, on the
# principal's word (issue 1881). Until that code exists the grant is unused.
# The Deploy workflow's step resolves the group a merged fix names, with this account's token.
resource "google_service_account_iam_member" "deployer_mints_alert_triage_resolver" {
  for_each           = google_service_account.deployer
  service_account_id = google_service_account.alert_triage_resolver.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${each.value.email}"
}

# The deployer reads the plugin's GitHub sign-in identity so it can accept a marker only from
# PRs the plugin opened and only the plugin edited. It never uses the token to write.
resource "google_secret_manager_secret_iam_member" "deployer_reads_alert_triage_oauth" {
  for_each  = google_service_account.deployer
  project   = var.project_id
  secret_id = "alert-triage-github-oauth-token"
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${each.value.email}"
}

resource "google_service_account_iam_member" "plugin_run_mints_alert_triage_resolver" {
  service_account_id = google_service_account.alert_triage_resolver.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.plugin_run_member
}
