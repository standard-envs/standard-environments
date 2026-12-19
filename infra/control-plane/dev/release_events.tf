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
  # Which VM reads which object: the main VM's release.json, and zero.json for the Zero VM.
  release_readers = merge(
    { for name in local.main_vm : "main" => { object = "release.json", member = local.runtime_sa_member } },
    { for name in local.zero_pilot : "zero" => { object = "zero.json", member = "serviceAccount:${google_service_account.zero[name].email}" } if length(local.main_vm) > 0 },
  )
  # Who waits on a VM's reports: Deploy, and the operator releasing by hand (`mise run main-vm:release`, `zero:release`).
  release_report_waiters = {
    for pair in setproduct(keys(local.release_readers), ["deployer", "operator"]) : "${pair[0]}-${pair[1]}" => {
      vm     = pair[0]
      suffix = pair[1] == "deployer" ? "" : "-operator"
      member = pair[1] == "deployer" ? "serviceAccount:${google_service_account.deployer["ge-dev-main"].email}" : var.operator_impersonator_member
    }
  }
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

# The VM's containers share this identity and can take a wake. set-release.sh and set-zero-release.sh
# restart the agent after each write, so a taken wake holds a release back only when their SSH failed.
resource "google_pubsub_subscription_iam_member" "vm_reads_release_changes" {
  for_each     = local.release_readers
  subscription = google_pubsub_subscription.release_changes[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = each.value.member
}

resource "google_pubsub_topic" "release_reports" {
  for_each   = local.main_vm
  name       = "ge-dev-release-reports"
  depends_on = [google_project_service.required]
}

# A container could publish a false report, as it could write the guest attribute it replaces.
resource "google_pubsub_topic_iam_member" "vm_reports_release" {
  for_each = local.release_readers
  topic    = google_pubsub_topic.release_reports["ge-dev-main"].name
  role     = "roles/pubsub.publisher"
  member   = each.value.member
}

# One per VM and waiter: a wait never takes the other VM's report, and waiters sharing one would ack the
# reports each skips. The set scripts add -operator to the metadata's name unless Deploy runs them.
resource "google_pubsub_subscription" "release_reports" {
  for_each                   = local.release_report_waiters
  name                       = "ge-dev-${each.value.vm}-release-reports${each.value.suffix}"
  topic                      = google_pubsub_topic.release_reports["ge-dev-main"].id
  filter                     = "attributes.vm = \"${each.value.vm}\""
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Each waiter reads only its own subscription.
resource "google_pubsub_subscription_iam_member" "release_reports_readers" {
  for_each     = local.release_report_waiters
  subscription = google_pubsub_subscription.release_reports[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = each.value.member
}
