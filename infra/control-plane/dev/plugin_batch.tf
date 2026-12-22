# In-app plugins whose manifest says `lane = "gcpbatch"` run as a Batch job on a whole VM
# (`ge_core.adapters.batch_plugin_jobs`), as the plugin-run account, with the image each
# release sets on the Cloud Run job. Batch publishes each job's state to this topic.

data "google_project" "plugin_batch" {}

resource "google_pubsub_topic" "plugin_batch_events" {
  name       = "ge-plugin-batch-events"
  depends_on = [google_project_service.required]
}

resource "google_pubsub_subscription" "plugin_batch_events" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.plugin_batch_events.name}-${each.key}"
  topic    = google_pubsub_topic.plugin_batch_events.id
  # The consumer commits a row before it acks; 60 s outlasts a slow commit without a redelivery.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Batch's service agent sends the job's state notices.
resource "google_pubsub_topic_iam_member" "batch_publishes_plugin_events" {
  topic  = google_pubsub_topic.plugin_batch_events.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:service-${data.google_project.plugin_batch.number}@gcp-sa-cloudbatch.iam.gserviceaccount.com"
}

resource "google_pubsub_subscription_iam_member" "worker_consumes_plugin_batch_events" {
  for_each     = google_pubsub_subscription.plugin_batch_events
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.batch_worker
}

# On a Batch VM the plugin-run account is the VM's: it reports to Batch, writes logs and
# pulls the release image, as the trial runner's account does (infra/gcpbatch).
resource "google_project_iam_member" "plugin_run_batch_vm" {
  for_each = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/artifactregistry.reader",
  ])
  project = var.project_id
  role    = each.value
  member  = local.plugin_run_member
}

locals {
  # The name infra/gcpbatch gives the repository it creates.
  image_repository = jsondecode(file("${path.module}/../../../packages/ge-core/src/ge_core/registry_cleanup.json")).repository
}

# The VM pulls the release's plugin-run image from this repository.
# Review note: this does not narrow the account yet. Its project-wide reader (plugin_run_batch_vm)
# stays until STA-1424 removes it in a later release, since an IAM change takes minutes to spread.
resource "google_artifact_registry_repository_iam_member" "plugin_run_reads_images" {
  location   = var.region
  repository = local.image_repository
  role       = "roles/artifactregistry.reader"
  member     = local.plugin_run_member
}

# Batch needs the submitting worker to act as the VM's account.
resource "google_service_account_iam_member" "worker_uses_plugin_run" {
  service_account_id = google_service_account.plugin_run.name
  role               = "roles/iam.serviceAccountUser"
  member             = local.batch_worker
}
