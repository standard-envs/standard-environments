# A sandbox build's log, over Pub/Sub. The sink passes a builder's serial port 1 lines that start
# with se-build: and no other line, because boot output names the zone and project.

resource "google_pubsub_topic" "sandbox_build_logs" {
  name       = "se-sandbox-build-logs"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

# Review (pre-push), kept: each deployment's subscription gets every builder's lines, as with VM
# events. One launcher account reads them all, so a worker must drop images it does not hold.
resource "google_pubsub_subscription" "sandbox_build_logs" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.sandbox_build_logs.name}-${each.key}"
  topic    = google_pubsub_topic.sandbox_build_logs.id
  labels   = local.labels
  # Review (pre-push), kept: as in events.tf, but these are this stream's own and may differ.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

resource "google_logging_project_sink" "sandbox_build_logs" {
  name                   = "se-sandbox-build-logs"
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.sandbox_build_logs.id}"
  unique_writer_identity = true
  # Google labels each serial entry with the VM's name; resource.labels holds only its number.
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "logName=\"projects/${var.sandbox_project_id}/logs/serialconsole.googleapis.com%2Fserial_port_1_output\"",
    "labels.\"compute.googleapis.com/resource_name\"=~\"^se-sbx-build-\"",
    "textPayload=~\"^se-build:\"",
  ])
}

resource "google_pubsub_topic_iam_member" "sink_publishes_sandbox_build_logs" {
  topic  = google_pubsub_topic.sandbox_build_logs.name
  role   = "roles/pubsub.publisher"
  member = google_logging_project_sink.sandbox_build_logs.writer_identity
}

resource "google_pubsub_subscription_iam_member" "launcher_reads_sandbox_build_logs" {
  for_each     = google_pubsub_subscription.sandbox_build_logs
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.launcher_member
}
