# The shared CAS bucket predates Terraform; import it in place so Deploy manages its
# browser signed-put CORS rule without touching any existing bucket settings.
import {
  to = google_storage_bucket.cas
  id = "${var.project_id}-cas"
}

resource "google_storage_bucket" "cas" {
  name                        = "${var.project_id}-cas"
  project                     = var.project_id
  location                    = upper(var.region)
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  labels = {
    data_class  = "cas"
    environment = "poc"
    system      = "general-environments"
  }

  versioning {
    enabled = true
  }

  soft_delete_policy {
    retention_duration_seconds = 604800
  }

  # Browser trace uploads PUT straight to GCS signed URLs from the app origin.
  cors {
    origin          = ["https://${var.public_web_host}"]
    method          = ["PUT"]
    response_header = ["Content-Type", "x-goog-content-length-range"]
    max_age_seconds = 3600
  }

  lifecycle {
    prevent_destroy = true
  }
}
