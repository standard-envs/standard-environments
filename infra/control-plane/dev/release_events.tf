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

# The VM's containers share this identity and can take a wake. The set scripts restart the agent after each write, so a
# release is held back only when a taken wake meets a stop that failed or waited out the lock, or the restart failed.
# Review finding (PR 4210, the ge-billing job shares the runtime account and so this grant): no added reach. Only the
# VM agents pull a release-changes subscription, named from instance metadata (ge-release.sh, ge-zero-release.sh);
# the job runs main's release image, whose code pulls none, and only the deployer sets what it runs (billing_job.tf).
resource "google_pubsub_subscription_iam_member" "vm_reads_release_changes" {
  for_each     = local.release_readers
  subscription = google_pubsub_subscription.release_changes[each.key].name
  role         = "roles/pubsub.subscriber"
  member       = each.value.member
}

# One topic per VM, published only by that VM, so neither can send the other's report. A container
# on a VM could still send a false report of its own, as it could write the guest attribute this replaces.
resource "google_pubsub_topic" "release_reports" {
  for_each   = local.release_readers
  name       = "ge-dev-${each.key}-release-reports"
  depends_on = [google_project_service.required]
}

# Review finding (PR 4210, the ge-billing job shares the runtime account): no added reach, since only the deployer
# sets what that job runs (billing_job.tf), and it runs main's release image, whose code already runs as this
# account on the VM; a deployer that could fake a report is the waiter itself.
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
