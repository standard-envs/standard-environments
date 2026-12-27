resource "google_pubsub_topic" "bake_events" {
  name       = "${local.name}-bake-events"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

# Each bake creates its own temporary subscription before it boots the VM.
resource "google_logging_project_sink" "bake_events" {
  name                   = google_pubsub_topic.bake_events.name
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.bake_events.id}"
  unique_writer_identity = true
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "protoPayload.resourceName:\"/instances/ge-bake-\"",
    join(" OR ", [
      "((log_id(\"cloudaudit.googleapis.com/system_event\") AND protoPayload.methodName=\"compute.instances.guestTerminate\")",
      "(log_id(\"cloudaudit.googleapis.com/activity\") AND operation.last=true AND protoPayload.methodName=~\"^(v1|beta|alpha)[.]compute[.]instances[.]stop$\"))",
    ]),
  ])
}

resource "google_pubsub_topic_iam_member" "sink_publishes_bake_events" {
  topic  = google_pubsub_topic.bake_events.name
  role   = "roles/pubsub.publisher"
  member = google_logging_project_sink.bake_events.writer_identity
}
