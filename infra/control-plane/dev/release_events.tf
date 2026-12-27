# Release events (ADR-0011 decision 7): a write to the release bucket wakes the VM that reads it, and
# each VM publishes what it applied for Deploy to wait on; the notification only observes the bucket.

data "google_storage_project_service_account" "release" {}

resource "google_pubsub_topic" "release_changes" {
  for_each   = local.main_vm
  name       = "ge-dev-release-changes"
  depends_on = [google_project_service.required]
}

# Google's Cloud Storage notification docs: the project's Cloud Storage service agent publishes.
resource "google_pubsub_topic_iam_member" "gcs_publishes_release_changes" {
  for_each = local.main_vm
  topic    = google_pubsub_topic.release_changes[each.key].name
  role     = "roles/pubsub.publisher"
  member   = "serviceAccount:${data.google_storage_project_service_account.release.email_address}"
}

# No prefix: the bucket holds release.json and zero.json, and each subscription takes one.
resource "google_storage_notification" "release_objects" {
  for_each       = local.main_vm
  bucket         = google_storage_bucket.main_vm_release[each.key].name
  payload_format = "JSON_API_V1"
  topic          = google_pubsub_topic.release_changes[each.key].id
  event_types    = ["OBJECT_FINALIZE"]
  depends_on     = [google_pubsub_topic_iam_member.gcs_publishes_release_changes]
}

locals {
  # Which VM reads which object: the main VM's release.json, and zero.json for the Zero VM while the Zero pilot is on.
  release_readers = merge(
    { for name in local.main_vm : "main" => { object = "release.json", member = local.runtime_sa_member } },
    { for name in local.zero_pilot : "zero" => { object = "zero.json", member = "serviceAccount:${google_service_account.zero[name].email}" } if length(local.main_vm) > 0 },
  )
}

# The agent acks on receipt and rereads its object under its own lock, so a copy or a
# reordered message changes nothing; one that lands while it is down waits here.
resource "google_pubsub_subscription" "release_changes" {
  for_each                   = local.release_readers
  name                       = "ge-dev-${each.key}-release-changes"
  topic                      = google_pubsub_topic.release_changes["ge-dev-main"].id
  filter                     = "attributes.objectId = \"${each.value.object}\""
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Main and ge-billing share the runtime account (main_vm.tf, billing_job.tf) and can both acknowledge
# main's wakes. The setters request a restart for a startup read unless the stop times out on the lock.
resource "google_pubsub_subscription_iam_member" "vm_reads_release_changes" {
  for_each     = local.release_readers
  subscription = google_pubsub_subscription.release_changes[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = each.value.member
}

# Separate topics keep the main and Zero publisher grants independent.
resource "google_pubsub_topic" "release_reports" {
  for_each   = local.release_readers
  name       = "ge-dev-${each.key}-release-reports"
  depends_on = [google_project_service.required]
}

# Deploy trusts reports from the account, including ge-billing for main (PR 4210).
# Deploy sets that job's control-plane image. Its scheduler has the invoker role (billing_job.tf).
resource "google_pubsub_topic_iam_member" "vm_reports_release" {
  for_each = local.release_readers
  topic    = google_pubsub_topic.release_reports[each.key].name
  role     = "roles/pubsub.publisher"
  member   = each.value.member
}

# Deploy is its one reader: waiters sharing one would ack the reports each skips, so a hand release
# waits on none (set-release.sh, set-zero-release.sh).
resource "google_pubsub_subscription" "release_reports" {
  for_each                   = local.release_readers
  name                       = "ge-dev-${each.key}-release-reports"
  topic                      = google_pubsub_topic.release_reports[each.key].id
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

resource "google_pubsub_subscription_iam_member" "release_reports_readers" {
  for_each     = local.release_readers
  subscription = google_pubsub_subscription.release_reports[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.deployer["ge-dev-main"].email}"
}
