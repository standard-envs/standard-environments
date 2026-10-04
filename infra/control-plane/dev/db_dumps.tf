# The read-only identity the operator's Mac dumps `ge` as each night (infra/db-dumps): it can
# log in to Cloud SQL and SELECT (grant_db_dump.sql), and the dumps stay on that Mac.

locals {
  db_dump_sa      = "serviceAccount:${google_service_account.db_dump.email}"
  db_dump_db_user = trimsuffix(google_service_account.db_dump.email, ".gserviceaccount.com")
}

resource "google_service_account" "db_dump" {
  account_id   = "ge-dev-db-dump"
  display_name = "GE dev nightly database dump"
}

resource "google_project_iam_member" "db_dump_cloud_sql" {
  for_each = toset(["roles/cloudsql.client", "roles/cloudsql.instanceUser"])
  project  = var.project_id
  role     = each.value
  member   = local.db_dump_sa
}

# SELECT only, from grant_db_dump.sql; no cloudsqlsuperuser.
resource "google_sql_user" "db_dump" {
  project         = var.project_id
  name            = local.db_dump_db_user
  instance        = module.ge_database.instance_name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

# The operator's Mac acts as the dump account; nothing else can.
resource "google_service_account_iam_member" "db_dump_operator" {
  service_account_id = google_service_account.db_dump.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = var.operator_impersonator_member
}

output "db_dump_service_account" {
  value = google_service_account.db_dump.email
}

output "db_dump_database_user" {
  value = google_sql_user.db_dump.name
}
