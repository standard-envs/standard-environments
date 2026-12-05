mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

variables {
  developers = {}
}

run "cas_bucket_mirrors_live_settings_and_cors" {
  command = plan

  assert {
    condition     = google_storage_bucket.cas.name == "${var.project_id}-cas"
    error_message = "CAS bucket name must match <project_id>-cas."
  }

  assert {
    condition     = google_storage_bucket.cas.location == upper(var.region)
    error_message = "CAS bucket location must match the upper-cased region."
  }

  assert {
    condition     = google_storage_bucket.cas.storage_class == "STANDARD"
    error_message = "CAS bucket storage_class must stay STANDARD."
  }

  assert {
    condition     = google_storage_bucket.cas.uniform_bucket_level_access
    error_message = "CAS bucket must keep uniform bucket-level access enabled."
  }

  assert {
    condition     = google_storage_bucket.cas.public_access_prevention == "enforced"
    error_message = "CAS bucket must enforce public access prevention."
  }

  assert {
    condition     = google_storage_bucket.cas.versioning[0].enabled == true
    error_message = "CAS bucket must keep object versioning enabled."
  }

  assert {
    condition     = google_storage_bucket.cas.soft_delete_policy[0].retention_duration_seconds == 604800
    error_message = "CAS bucket must keep its 7-day soft delete retention."
  }

  assert {
    condition     = length(google_storage_bucket.cas.lifecycle_rule) == 0
    error_message = "CAS bucket must keep no lifecycle rules."
  }

  assert {
    condition     = google_storage_bucket.cas.labels == tomap({ data_class = "cas", environment = "poc", system = "general-environments" })
    error_message = "CAS bucket must preserve its live labels."
  }

  assert {
    condition     = length(google_storage_bucket.cas.cors) == 1
    error_message = "CAS bucket must declare exactly one CORS rule for browser signed-put uploads."
  }

  assert {
    condition     = google_storage_bucket.cas.cors[0].origin == tolist(["https://${var.public_web_host}"])
    error_message = "CAS CORS origin must derive exclusively from https://<var.public_web_host>."
  }

  assert {
    condition     = google_storage_bucket.cas.cors[0].method == tolist(["PUT"])
    error_message = "CAS CORS must allow PUT only."
  }

  assert {
    condition     = google_storage_bucket.cas.cors[0].response_header == tolist(["Content-Type", "x-goog-content-length-range"])
    error_message = "CAS CORS must allow only Content-Type and x-goog-content-length-range."
  }

  assert {
    condition     = google_storage_bucket.cas.cors[0].max_age_seconds == 3600
    error_message = "CAS CORS max_age_seconds must be 3600."
  }
}

run "cas_cors_origin_follows_public_web_host_override" {
  command = plan

  variables {
    public_web_host = "app.example.test"
  }

  assert {
    condition     = google_storage_bucket.cas.cors[0].origin == tolist(["https://app.example.test"])
    error_message = "CAS CORS origin must update when public_web_host changes."
  }
}
