# Live-relay object writes: the agent VM's pushes under jobs/<job>/agent/live/ announce
# themselves on one topic (OBJECT_FINALIZE), each deployment pulls its own subscription, and
# the worker turns a relay-path notice into a wake for the open trial streams. The
# notification only observes the bucket: nothing here changes, deletes or ages an object.

data "google_storage_project_service_account" "gcs" {}

resource "google_pubsub_topic" "relay_events" {
  name       = "${local.name}-relay-events"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "relay_events" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.relay_events.name}-${each.key}"
  topic    = google_pubsub_topic.relay_events.id
  labels   = local.labels
  # The consumer announces and commits before it acks; 60 s outlasts a slow commit.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Google's Cloud Storage notification docs: the project's Cloud Storage service agent publishes.
resource "google_pubsub_topic_iam_member" "gcs_publishes_relay_events" {
  topic  = google_pubsub_topic.relay_events.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

# JSON_API_V1 is the format recorded for the fixture (the parse reads only `objectId`); the
# jobs/ prefix is the whole run record, of which only agent/live/ objects are parsed.
# Review, shown invalid: depends_on orders the IAM write ahead of notification creation
# (matching infra/litellm/gcp/call_records.tf), and CLAUDE.md Code rules 10-11 forbid
# adding a timed wait or extra provider for first-apply lag.
resource "google_storage_notification" "relay_objects" {
  bucket             = google_storage_bucket.batch.name
  payload_format     = "JSON_API_V1"
  topic              = google_pubsub_topic.relay_events.id
  event_types        = ["OBJECT_FINALIZE"]
  object_name_prefix = "jobs/"
  depends_on         = [google_pubsub_topic_iam_member.gcs_publishes_relay_events]
}

# The worker process builds every Google client as this account (gcp_batch/credentials.py).
resource "google_pubsub_subscription_iam_member" "worker_consumes_relay_events" {
  for_each     = google_pubsub_subscription.relay_events
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.worker.email}"
}
