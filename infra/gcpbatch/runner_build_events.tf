# The provider, signer Cloud Build settings and recovery topic share project_id.
# Changing the example project requires updating those activation settings together.
variable "runner_build_event_instances" {
  type = map(object({
    controller_service_account = string
    build_service_account      = string
    deployment                 = string
  }))
  default = {}
}

variable "runner_build_events_subscription_prefix" {
  type    = string
  default = "ge-runner-build-events"
}

resource "google_pubsub_topic" "runner_build_events" {
  for_each   = var.runner_build_event_instances
  name       = "${var.runner_build_events_subscription_prefix}-${each.key}"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic" "runner_build_recovery" {
  count      = length(var.runner_build_event_instances) > 0 ? 1 : 0
  name       = "ge-runner-build-recovery"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "runner_build_events" {
  for_each                   = var.runner_build_event_instances
  name                       = "${var.runner_build_events_subscription_prefix}-${each.key}"
  topic                      = google_pubsub_topic.runner_build_events[each.key].id
  labels                     = merge(local.labels, { ge-deployment = each.value.deployment })
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy { ttl = "" }
}

# Review, shown invalid: keys name signer hosts, not arbitrary suffixes, and
# ge_orchestrator/runner_build_events.py:291 appends "-recovery" to the event
# subscription path directly, so inserting a family segment would break consumers.
resource "google_pubsub_subscription" "runner_build_recovery" {
  for_each                   = var.runner_build_event_instances
  name                       = "${var.runner_build_events_subscription_prefix}-${each.key}-recovery"
  topic                      = google_pubsub_topic.runner_build_recovery[0].id
  labels                     = merge(local.labels, { ge-deployment = each.value.deployment })
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy { ttl = "" }
}

resource "google_pubsub_topic_iam_member" "cloud_build_publishes_events" {
  for_each = var.runner_build_event_instances
  topic  = google_pubsub_topic.runner_build_events[each.key].name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-cloudbuild.iam.gserviceaccount.com"
}

# A non-default build identity needs publisher on its custom topic.
# The grant is host-scoped; the subscriber bounds untrusted hint work.
resource "google_pubsub_topic_iam_member" "runner_build_publishes_events" {
  for_each = var.runner_build_event_instances
  topic    = google_pubsub_topic.runner_build_events[each.key].name
  role     = "roles/pubsub.publisher"
  member   = "serviceAccount:${each.value.build_service_account}"
}

resource "google_pubsub_topic_iam_member" "worker_reconciles_runner_builds" {
  count  = length(google_pubsub_topic.runner_build_recovery)
  topic  = google_pubsub_topic.runner_build_recovery[0].name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_custom_role" "runner_build_event_metadata" {
  count       = length(var.runner_build_event_instances) > 0 ? 1 : 0
  role_id     = "geRunnerBuildEventMetadata"
  title       = "Read own runner build subscription"
  permissions = ["pubsub.subscriptions.get"]
}

resource "google_pubsub_subscription_iam_member" "runner_build_consumer" {
  for_each     = var.runner_build_event_instances
  subscription = google_pubsub_subscription.runner_build_events[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${each.value.controller_service_account}"
}

resource "google_pubsub_subscription_iam_member" "runner_build_metadata" {
  for_each     = var.runner_build_event_instances
  subscription = google_pubsub_subscription.runner_build_events[each.key].name
  role         = google_project_iam_custom_role.runner_build_event_metadata[0].name
  member       = "serviceAccount:${each.value.controller_service_account}"
}

resource "google_pubsub_subscription_iam_member" "runner_recovery_consumer" {
  for_each     = var.runner_build_event_instances
  subscription = google_pubsub_subscription.runner_build_recovery[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${each.value.controller_service_account}"
}

resource "google_pubsub_subscription_iam_member" "runner_recovery_metadata" {
  for_each     = var.runner_build_event_instances
  subscription = google_pubsub_subscription.runner_build_recovery[each.key].name
  role         = google_project_iam_custom_role.runner_build_event_metadata[0].name
  member       = "serviceAccount:${each.value.controller_service_account}"
}

output "runner_build_event_subscriptions" {
  value = { for host, sub in google_pubsub_subscription.runner_build_events : host => sub.id }
}

output "runner_build_events_recovery_topic" {
  value = try(google_pubsub_topic.runner_build_recovery[0].id, null)
}

output "runner_build_recovery_subscriptions" {
  value = { for host, sub in google_pubsub_subscription.runner_build_recovery : host => sub.id }
}
