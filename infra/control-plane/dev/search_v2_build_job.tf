# The builder logs in with IAM. The migrator grants table access with grant_search_v2_build.sql.
resource "google_service_account" "search_v2_builder" {
  for_each     = local.main_vm
  account_id   = "ge-dev-search-v2-builder"
  display_name = "GE dev Search v2 index builder"
  depends_on   = [google_project_service.required]
}

resource "google_sql_user" "search_v2_builder" {
  for_each        = local.main_vm
  project         = var.project_id
  name            = trimsuffix(google_service_account.search_v2_builder[each.key].email, ".gserviceaccount.com")
  instance        = module.ge_database.instance_name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

resource "google_project_iam_member" "search_v2_builder" {
  for_each = var.main_vm_enabled ? toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/serviceusage.serviceUsageConsumer",
  ]) : toset([])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${one(values(google_service_account.search_v2_builder)).email}"
}

# GcsStorage lists on startup and probes the digest before a generation-zero upload.
resource "google_project_iam_custom_role" "search_v2_cas" {
  for_each    = local.main_vm
  project     = var.project_id
  role_id     = "geSearchV2Cas"
  title       = "GE Search v2 index publication"
  permissions = ["storage.objects.list", "storage.objects.get", "storage.objects.create"]
  depends_on  = [google_project_service.required]
}

resource "google_storage_bucket_iam_member" "search_v2_builder" {
  for_each = local.main_vm
  bucket   = google_storage_bucket.cas.name
  role     = google_project_iam_custom_role.search_v2_cas[each.key].id
  member   = "serviceAccount:${google_service_account.search_v2_builder[each.key].email}"
}

resource "google_cloud_run_v2_job" "search_v2_build" {
  for_each            = local.main_vm
  name                = "ge-search-v2-build"
  location            = var.region
  deletion_protection = false

  # The 2026-12-29 build stalled the control worker. Give each build its own task and deadline.
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account       = google_service_account.search_v2_builder[each.key].email
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
      max_retries           = 0
      timeout               = "600s"

      vpc_access {
        egress = "PRIVATE_RANGES_ONLY"
        network_interfaces {
          network    = google_compute_network.app.name
          subnetwork = google_compute_subnetwork.app.name
        }
      }

      containers {
        # Deploy replaces the bootstrap image with the release's non-root control plane.
        image   = "us-docker.pkg.dev/cloudrun/container/job@sha256:294def81003bcc370b203d203d9d436210b9618c974b87a54003b9b3c61c41e0"
        command = ["python", "-m", "ge_worker.search_v2_build_job"]
        resources {
          limits = {
            cpu    = "2"
            memory = "4Gi"
          }
        }
        dynamic "env" {
          for_each = {
            GE_API_DATABASE_URL                 = "postgresql+asyncpg://${urlencode(google_sql_user.search_v2_builder[each.key].name)}@/${module.ge_database.database_name}"
            GE_API_CLOUD_SQL_INSTANCE           = module.ge_database.instance_connection_name
            GE_API_CLOUD_SQL_IP_TYPE            = "private"
            GE_ENVIRONMENT_NAME                 = "prod"
            GE_IDENTITY__BACKEND                = "oidc"
            GE_STORAGE__BACKEND                 = "gcs"
            GE_STORAGE__BUCKET                  = google_storage_bucket.cas.name
            GE_STORAGE__PROJECT                 = var.project_id
            GE_STORAGE__SIGNING_SERVICE_ACCOUNT = google_service_account.search_v2_builder[each.key].email
          }
          content {
            name  = env.key
            value = env.value
          }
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

resource "google_cloud_run_v2_job_iam_member" "runtime_runs_search_v2" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.search_v2_build[each.key].name
  location = google_cloud_run_v2_job.search_v2_build[each.key].location
  role     = "roles/run.invoker"
  member   = local.runtime_sa_member
}

resource "google_project_iam_custom_role" "search_v2_execution" {
  for_each    = local.main_vm
  project     = var.project_id
  role_id     = "geSearchV2Execution"
  title       = "GE Search v2 execution tracking"
  permissions = ["run.executions.get", "run.executions.cancel"]
  depends_on  = [google_project_service.required]
}

resource "google_cloud_run_v2_job_iam_member" "runtime_follows_search_v2" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.search_v2_build[each.key].name
  location = google_cloud_run_v2_job.search_v2_build[each.key].location
  role     = google_project_iam_custom_role.search_v2_execution[each.key].id
  member   = local.runtime_sa_member
}

resource "google_cloud_run_v2_job_iam_member" "deployer_updates_search_v2" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.search_v2_build[each.key].name
  location = google_cloud_run_v2_job.search_v2_build[each.key].location
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_search_v2_builder" {
  for_each           = local.main_vm
  service_account_id = google_service_account.search_v2_builder[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[each.key].email}"
}
