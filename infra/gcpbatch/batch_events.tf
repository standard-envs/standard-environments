# Batch job state notifications (JOB_STATE_CHANGED) land on one topic; each deployment
# pulls its own subscription and drops events for jobs it does not own.

resource "google_pubsub_topic" "batch_events" {
  name       = "${local.name}-events"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "batch_events" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.batch_events.name}-${each.key}"
  topic    = google_pubsub_topic.batch_events.id
  labels   = local.labels
  # The consumer commits a row before it acks; 60 s outlasts a slow commit without a redelivery.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Google's Batch notification docs: the Batch service agent publishes the job's messages.
# Review, shown invalid: in production only the Batch service agent holds publisher on
# ge-batch-events and publishes succeed; TB14 (okf/architectures/security-threat-model.md)
# forbids granting VM runner or canary SAs publisher.
resource "google_pubsub_topic_iam_member" "batch_agent_publishes" {
  topic  = google_pubsub_topic.batch_events.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-cloudbatch.iam.gserviceaccount.com"
}

# The worker process builds every Google client as this account (gcp_batch/credentials.py).
resource "google_pubsub_subscription_iam_member" "worker_consumes_batch_events" {
  for_each     = google_pubsub_subscription.batch_events
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.worker.email}"
}
