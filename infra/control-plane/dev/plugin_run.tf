# The Cloud Run job in-app plugins run in (`ge_core.plugin_exec`); the worker starts one
# execution per analysis with the run's order as an env override.

locals {
  plugin_run_member = "serviceAccount:${google_service_account.plugin_run.email}"
  batch_worker      = "serviceAccount:ge-batch-worker@${var.project_id}.iam.gserviceaccount.com"
}

# The job's own account: the agent runs in a sandbox that cannot reach it.
resource "google_service_account" "plugin_run" {
  account_id   = "ge-dev-plugin-run"
  display_name = "GE dev in-app plugin run"
}

# It reads the staged skill and inputs and writes the report and result; put_file and
# put_bytes publish through `staging/`, and delete only there.
resource "google_storage_bucket_iam_member" "plugin_run_cas" {
  for_each = toset(["roles/storage.objectViewer", "roles/storage.objectCreator"])
  bucket   = "${var.project_id}-cas"
  role     = each.value
  member   = local.plugin_run_member
}

resource "google_storage_bucket_iam_member" "plugin_run_cas_staging" {
  bucket = "${var.project_id}-cas"
  role   = "roles/storage.objectUser"
  member = local.plugin_run_member
  condition {
    title      = "cas-staging-delete"
    expression = "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/staging/\")"
  }
}

# The storage adapter bills its calls to the project (quota_project_id).
resource "google_project_iam_member" "plugin_run_quota" {
  project = var.project_id
  role    = "roles/serviceusage.serviceUsageConsumer"
  member  = local.plugin_run_member
}

# The provider has no sandbox launcher field, so Terraform creates the job and each
# release sets its image with `--sandbox-launcher` (deploy.yml); the template is theirs.
resource "google_cloud_run_v2_job" "plugin_run" {
  name                = "ge-plugin-run"
  location            = var.region
  deletion_protection = true

  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account       = google_service_account.plugin_run.email
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
      max_retries           = 0
      # The longest a manifest's `agent_timeout_sec` may ask; each run overrides it.
      timeout = "21600s"
      containers {
        image = "us-docker.pkg.dev/cloudrun/container/job:latest"
        resources {
          limits = {
            cpu    = "2"
            memory = "8Gi"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [template, client, client_version, launch_stage]
  }

  depends_on = [google_project_service.required]
}

# The worker starts, polls and cancels executions; it never changes the job.
resource "google_cloud_run_v2_job_iam_member" "worker_runs_plugin_job" {
  for_each = toset(["roles/run.jobsExecutorWithOverrides", "roles/run.viewer"])
  name     = google_cloud_run_v2_job.plugin_run.name
  location = google_cloud_run_v2_job.plugin_run.location
  role     = each.value
  member   = local.batch_worker
}

# Each release points the job at its image, which deploys it as the job's account.
# Review note: run.developer's run and delete add no reach. Whoever sets the image already
# runs any code as ge-dev-plugin-run, as the deployer already does for the VM's runtime
# account; only deploy.yml on main, in production, acts as it.
resource "google_cloud_run_v2_job_iam_member" "deployer_updates_plugin_job" {
  for_each = local.main_vm
  name     = google_cloud_run_v2_job.plugin_run.name
  location = google_cloud_run_v2_job.plugin_run.location
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# Cloud Run resolves a job's new image as the caller, so the deployer reads the repository.
resource "google_artifact_registry_repository_iam_member" "deployer_reads_images" {
  for_each   = local.main_vm
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_plugin_run" {
  for_each           = local.main_vm
  service_account_id = google_service_account.plugin_run.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[each.key].email}"
}
