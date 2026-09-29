# Nightly logical dumps of `ge`, kept until someone deletes them by hand: no lifecycle
# rule deletes a dump, and the job that writes them can only create objects.

locals {
  db_dump_job_name = "ge-dev-db-dump"
  db_dump_job      = var.db_dump_image != null ? toset([local.db_dump_job_name]) : toset([])
  db_dump_sa       = "serviceAccount:${google_service_account.db_dump.email}"
  db_dump_db_user  = trimsuffix(google_service_account.db_dump.email, ".gserviceaccount.com")
}

resource "google_storage_bucket" "db_dumps" {
  name                        = "${var.project_id}-db-dumps"
  location                    = var.region
  storage_class               = "ARCHIVE"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # A mistaken delete or overwrite by an owner stays recoverable.
  versioning {
    enabled = true
  }
  soft_delete_policy {
    retention_duration_seconds = 7776000
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.required]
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

# Create only: no read, list, overwrite or delete.
resource "google_storage_bucket_iam_member" "db_dump_creates" {
  bucket = google_storage_bucket.db_dumps.name
  role   = "roles/storage.objectCreator"
  member = local.db_dump_sa
}

resource "google_cloud_run_v2_job" "db_dump" {
  for_each            = local.db_dump_job
  name                = each.value
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.db_dump.email
      timeout         = "1800s"
      max_retries     = 1

      containers {
        image = var.db_dump_image
        # The dump is written to /tmp, which Cloud Run holds in memory.
        resources {
          limits = { cpu = "1", memory = "2Gi" }
        }
        env {
          name  = "GE_DB_DUMP_INSTANCE"
          value = module.ge_database.instance_connection_name
        }
        env {
          name  = "GE_DB_DUMP_USER"
          value = local.db_dump_db_user
        }
        env {
          name  = "GE_DB_DUMP_DATABASE"
          value = module.ge_database.database_name
        }
        env {
          name  = "GE_DB_DUMP_BUCKET"
          value = google_storage_bucket.db_dumps.name
        }
      }
    }
  }

  depends_on = [
    google_project_service.required,
    google_project_iam_member.db_dump_cloud_sql,
    google_storage_bucket_iam_member.db_dump_creates,
  ]
}

resource "google_service_account" "db_dump_schedule" {
  for_each     = local.db_dump_job
  account_id   = "ge-dev-db-dump-schedule"
  display_name = "GE dev nightly database dump scheduler"
}

resource "google_cloud_run_v2_job_iam_member" "db_dump_schedule_runs" {
  for_each = local.db_dump_job
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.db_dump[each.key].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.db_dump_schedule[each.key].email}"
}

resource "google_cloud_scheduler_job" "db_dump" {
  for_each    = local.db_dump_job
  name        = each.value
  description = "Nightly pg_dump of ge into ${google_storage_bucket.db_dumps.name}."
  region      = var.region
  schedule    = "30 5 * * *"
  time_zone   = "Etc/UTC"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "60s"
    max_backoff_duration = "600s"
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.db_dump[each.key].name}:run"
    body        = base64encode("{}")
    headers     = { "Content-Type" = "application/json" }
    oauth_token {
      service_account_email = google_service_account.db_dump_schedule[each.key].email
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.db_dump_schedule_runs]
}

# One alert when a night fails, one when no night has succeeded for 26 hours (which also
# covers a scheduler that never fires): 2 hours without a success, held for 24, so a new
# job's never-seen series also gets the full day before it counts as stale.
resource "google_monitoring_alert_policy" "db_dump" {
  for_each = {
    for kind, query in {
      failed = "sum(increase(run_googleapis_com:job_completed_execution_count{monitored_resource=\"cloud_run_job\",job_name=\"${local.db_dump_job_name}\",result=\"failed\"}[1h])) > 0"
      stale  = "absent_over_time(run_googleapis_com:job_completed_execution_count{monitored_resource=\"cloud_run_job\",job_name=\"${local.db_dump_job_name}\",result=\"succeeded\"}[2h])"
    } : kind => query if var.db_dump_image != null
  }
  display_name          = "ge-dev-db-dump ${each.key}"
  combiner              = "OR"
  notification_channels = [for channel in google_monitoring_notification_channel.alerts : channel.id]
  conditions {
    display_name = "ge-dev-db-dump ${each.key}"
    condition_prometheus_query_language {
      query    = each.value
      duration = each.key == "stale" ? "86400s" : "0s"
    }
  }
  depends_on = [google_project_service.required]
}

output "db_dump_bucket" {
  value = google_storage_bucket.db_dumps.name
}

output "db_dump_service_account" {
  value = google_service_account.db_dump.email
}

output "db_dump_database_user" {
  value = google_sql_user.db_dump.name
}
