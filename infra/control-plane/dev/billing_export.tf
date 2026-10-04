# Where Cloud Billing's detailed usage export lands, so costs are queryable by service and
# SKU; the export itself is switched on per billing account in the console.
resource "google_bigquery_dataset" "billing_export" {
  dataset_id                 = "billing_export"
  location                   = "US"
  description                = "Cloud Billing detailed usage cost export."
  delete_contents_on_destroy = false

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.required]
}
