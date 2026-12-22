# The service's own database on the app's instance. Terraform cannot set Postgres grants, so
# grant_refinement.sql closes the database to everyone else (README.md).
resource "google_sql_database" "refinement" {
  name     = "refinement"
  instance = var.cloud_sql_instance
  charset  = "UTF8"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_sql_user" "logins" {
  for_each        = toset(["service", "job"])
  name            = trimsuffix(google_service_account.this[each.key].email, ".gserviceaccount.com")
  instance        = var.cloud_sql_instance
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}
