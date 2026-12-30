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
        image = "us-docker.pkg.dev/cloudrun/container/job@sha256:294def81003bcc370b203d203d9d436210b9618c974b87a54003b9b3c61c41e0"
        resources {
          limits = {
            # Back to 2 and 8 GiB on 2026-11-12: the fixer whose web build died at 8 GiB (2026-11-09) is
            # on Batch since 2026-11-11, and no other hour's p99 passed 5.6 GiB (2026-10-29 to 11-12).
            # Review (Greptile): Terraform ignores this on the existing job, which gcloud set to
            # these limits; a release changes only its image, so they stay. A new job starts here.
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

# Each deployment receives execution-end hints for the plugin job and any Search builder.
locals {
  run_event_jobs = concat(
    [google_cloud_run_v2_job.plugin_run.name],
    [for builder in google_cloud_run_v2_job.search_v2_build : builder.name],
  )
}

resource "google_pubsub_topic" "run_events" {
  name       = "ge-run-events"
  depends_on = [google_project_service.required]
}

resource "google_pubsub_subscription" "run_events" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.run_events.name}-${each.key}"
  topic    = google_pubsub_topic.run_events.id
  # The consumer commits a row before it acks; 60 s outlasts a slow commit without a redelivery.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

resource "google_logging_project_sink" "run_events" {
  name                   = "ge-run-events"
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.run_events.id}"
  unique_writer_identity = true
  filter = join(" AND ", [
    "logName=\"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Fsystem_event\"",
    "resource.type=\"cloud_run_job\"",
    format("(%s)", join(" OR ", formatlist("resource.labels.job_name=\"%s\"", local.run_event_jobs))),
    "protoPayload.methodName=\"/Jobs.RunJob\"",
  ])
}

resource "google_pubsub_topic_iam_member" "sink_publishes_run_events" {
  topic  = google_pubsub_topic.run_events.name
  role   = "roles/pubsub.publisher"
  member = google_logging_project_sink.run_events.writer_identity
}

# The Pub/Sub client uses the Batch worker account (gcp_batch/credentials.py).
resource "google_pubsub_subscription_iam_member" "worker_consumes_run_events" {
  for_each     = google_pubsub_subscription.run_events
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.batch_worker
}
