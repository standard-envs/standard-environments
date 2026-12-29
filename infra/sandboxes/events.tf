# A sandbox VM can end without us: a host fault, a shutdown inside it, a person in the console.
# The sink routes Google's log entries about it to a topic each deployment pulls.

locals {
  # Review (pre-push), shown invalid: two methods are left out on purpose. The worker is to delete
  # a sandbox it finds stopped (STA-1161), so a later start tells it nothing. Google writes
  # terminateOnHostMaintenance only for a VM set to TERMINATE, and every sandbox size is an E2
  # (STA-1155), which by default migrates.
  vm_calls         = ["insert", "stop", "delete"]
  vm_system_events = ["deferredStop", "guestTerminate", "hostError", "preempted"]
  audit_logs       = "projects/${var.sandbox_project_id}/logs/cloudaudit.googleapis.com%2F"
  # As the Batch events: 60 s outlasts a slow commit without a redelivery.
  vm_event_ack_deadline = 60
  vm_event_retention    = "604800s"
}

resource "google_pubsub_topic" "sandbox_events" {
  name       = "se-sandbox-events"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "sandbox_events" {
  for_each                   = var.event_deployments
  name                       = "${google_pubsub_topic.sandbox_events.name}-${each.key}"
  topic                      = google_pubsub_topic.sandbox_events.id
  labels                     = local.labels
  ack_deadline_seconds       = local.vm_event_ack_deadline
  message_retention_duration = local.vm_event_retention
  expiration_policy {
    ttl = ""
  }
}

resource "google_pubsub_subscription" "bake_events" {
  name                       = "se-sandbox-host-bake-events"
  topic                      = google_pubsub_topic.sandbox_events.id
  labels                     = local.labels
  ack_deadline_seconds       = local.vm_event_ack_deadline
  message_retention_duration = local.vm_event_retention
  expiration_policy {
    ttl = ""
  }
}

# A call logs a start and an end entry, and only the end one passes: the VM has changed by then,
# and the ones in our logs hold no request body (2026-12-22). A console call may be beta.
resource "google_logging_project_sink" "sandbox_events" {
  name                   = "se-sandbox-events"
  destination            = "pubsub.googleapis.com/${google_pubsub_topic.sandbox_events.id}"
  unique_writer_identity = true
  # resourceName holds the project's id or number, depending on the caller: match the VM's name.
  filter = join(" AND ", [
    "resource.type=\"gce_instance\"",
    "protoPayload.resourceName:\"/instances/se-sbx-\"",
    join(" OR ", [
      "((logName=\"${local.audit_logs}activity\" AND operation.last=true AND protoPayload.methodName=~\"^(v1|beta|alpha)[.]compute[.]instances[.](${join("|", local.vm_calls)})$\")",
      "(logName=\"${local.audit_logs}system_event\" AND protoPayload.methodName=~\"^compute[.]instances[.](${join("|", local.vm_system_events)})$\"))",
    ]),
  ])
}

resource "google_pubsub_topic_iam_member" "sink_publishes_sandbox_events" {
  topic  = google_pubsub_topic.sandbox_events.name
  role   = "roles/pubsub.publisher"
  member = google_logging_project_sink.sandbox_events.writer_identity
}

resource "google_pubsub_subscription_iam_member" "launcher_reads_sandbox_events" {
  for_each     = google_pubsub_subscription.sandbox_events
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.launcher_member
}

resource "google_pubsub_subscription_iam_member" "deployer_reads_bake_events" {
  subscription = google_pubsub_subscription.bake_events.name
  role         = "roles/pubsub.subscriber"
  member       = local.deployer_member
}

resource "google_pubsub_subscription_iam_member" "baker_reads_bake_events" {
  subscription = google_pubsub_subscription.bake_events.name
  role         = "roles/pubsub.subscriber"
  member       = local.baker_member
}
