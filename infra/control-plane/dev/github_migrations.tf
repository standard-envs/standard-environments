resource "google_iam_workload_identity_pool" "github_migrations" {
  project                   = var.project_id
  workload_identity_pool_id = "ge-dev-github"
  display_name              = "GE dev GitHub"
  description               = "Keyless GitHub Actions identities for approved database migrations."
}

resource "google_iam_workload_identity_pool_provider" "github_migrations" {
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_migrations.workload_identity_pool_id
  workload_identity_pool_provider_id = "database-migrations"
  display_name                       = "Approved DB migrations"

  attribute_mapping = {
    "google.subject"                = "assertion.sub"
    "attribute.repository"          = "assertion.repository"
    "attribute.repository_id"       = "assertion.repository_id"
    "attribute.repository_owner_id" = "assertion.repository_owner_id"
    "attribute.workflow_ref"        = "assertion.workflow_ref"
    "attribute.actor_id"            = "assertion.actor_id"
  }
  attribute_condition = join(" && ", [
    "assertion.repository == '${var.github_repository}'",
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository_owner_id == '${var.github_repository_owner_id}'",
    # A tick's actor is the account that last changed its cron line, so only the owner's
    # line migrates; any other account's change fails here as a dispatch by it would.
    "assertion.actor_id == '${var.github_migration_approver_id}'",
    "assertion.event_name in ['workflow_dispatch', 'workflow_run', 'schedule']",
    "assertion.ref == 'refs/heads/main'",
    "assertion.sub == '${var.github_oidc_subject_prefix}:environment:${var.github_migration_environment}'",
    "assertion.workflow_ref == '${var.github_repository}/.github/workflows/migrate-database.yml@refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  depends_on = [google_project_service.required]
}

resource "google_service_account_iam_member" "github_migrator" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${module.ge_database.migrator_service_account}"
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github_migrations.name}/attribute.repository_id/${var.github_repository_id}"
}
