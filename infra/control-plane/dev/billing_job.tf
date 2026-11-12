# The Cloud Run job that imports the bill and prices the usage books, with its own CPU and
# connections, so accounting never shares the process that admits jobs.
# Review note (pre-push review): no alert watches a failed pass; alerting.tf reads only
# its cost-jump line. The sweeps it replaced logged a failure at WARNING, which no alert
# reads either, and the next pass starts from the watermark.

resource "google_cloud_run_v2_job" "billing" {
  for_each            = local.main_vm
  name                = "ge-billing"
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1
    template {
      # The runtime account already reads the export and logs in to Cloud SQL (KTD8).
      # Review finding (PR 1323, the deployer can run any image as this account) adds no
      # reach: only deploy.yml on main, in production, acts as the deployer (deployer.tf),
      # and code merged there already runs as this account on the VM.
      service_account       = module.ge_database.runtime_service_account
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
      # A failed pass loses nothing: the next one starts from the import's watermark.
      max_retries = 0
      # One schedule period, so two passes never overlap.
      timeout = "21600s"
      containers {
        # Terraform sets everything else; each release sets the image (deploy.yml).
        image   = "us-docker.pkg.dev/cloudrun/container/job@sha256:294def81003bcc370b203d203d9d436210b9618c974b87a54003b9b3c61c41e0"
        command = ["python", "-m", "ge_worker.billing_job"]
        resources {
          limits = {
            cpu    = "1"
            memory = "4Gi"
          }
        }
        env {
          name  = "GE_API_DATABASE_URL"
          value = "postgresql+asyncpg://${urlencode(module.ge_database.runtime_database_user)}@/${module.ge_database.database_name}"
        }
        env {
          name  = "GE_API_CLOUD_SQL_INSTANCE"
          value = module.ge_database.instance_connection_name
        }
        env {
          name  = "GE_WORKER_BILLING_EXPORT_TABLE"
          value = var.billing_export_table
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
      launch_stage,
    ]
  }

  depends_on = [google_project_service.required]
}

resource "google_service_account" "billing_scheduler" {
  for_each     = local.main_vm
  account_id   = "ge-dev-billing-scheduler"
  display_name = "GE dev billing job scheduler"
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs_billing" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.billing[each.key].name
  location = google_cloud_run_v2_job.billing[each.key].location
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.billing_scheduler[each.key].email}"
}

# Half an hour after the worker's `usage-close` sweep, so a pass prices what it closed.
resource "google_cloud_scheduler_job" "billing" {
  for_each  = local.main_vm
  name      = "ge-billing"
  region    = var.region
  schedule  = "30 */6 * * *"
  time_zone = "Etc/UTC"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.billing[each.key].name}:run"
    body        = base64encode("{}")
    headers     = { "Content-Type" = "application/json" }
    oauth_token {
      service_account_email = google_service_account.billing_scheduler[each.key].email
    }
  }

  depends_on = [
    google_project_service.required,
    google_cloud_run_v2_job_iam_member.scheduler_runs_billing,
  ]
}

# Each release points the job at its image, which deploys it as the runtime account, so the
# deployer can run any image as that account; only deploy.yml on main, in production, acts as it.
resource "google_cloud_run_v2_job_iam_member" "deployer_updates_billing_job" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.billing[each.key].name
  location = google_cloud_run_v2_job.billing[each.key].location
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_runtime" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/${module.ge_database.runtime_service_account}"
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[each.key].email}"
}
