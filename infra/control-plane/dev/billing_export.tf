# Where Cloud Billing's detailed usage export lands, so costs are queryable by service and
# SKU; the export itself is switched on per billing account in the console.
resource "google_bigquery_dataset" "billing_export" {
  dataset_id                 = "billing_export"
  location                   = "US"
  description                = "Cloud Billing detailed usage cost export."
  delete_contents_on_destroy = false
  # Kept in state, so the guard survives this block being removed (Codex PR 690).
  deletion_policy = "PREVENT"

  # Authoritative: billing records are owner-only, so the default projectReaders and
  # projectWriters grants (the compute SA holds basic Editor) never apply here.
  access {
    special_group = "projectOwners"
    role          = "OWNER"
  }
  # Google adds the export account as an owner when the export is enabled; match it.
  access {
    user_by_email = "billing-export-bigquery@system.gserviceaccount.com"
    role          = "OWNER"
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.required]
}
