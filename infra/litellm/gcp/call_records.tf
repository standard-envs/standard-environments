# Call records: ge_call_records.py writes one gzipped object per owned gateway call under
# users/<user>/sessions/<session>/, and each deployment's worker indexes it from the bucket's
# OBJECT_FINALIZE notice. The gateway may only create objects; workers clean them up.

# No lifecycle or retention rule (review 2026-11-10): records are kept until deleted, as the
# plan's rules for users say; the worker applies a configured expiry if one is chosen.
resource "google_storage_bucket" "call_records" {
  name                        = "${var.project_id}-gateway-calls"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  depends_on                  = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "gateway_creates_call_records" {
  bucket = google_storage_bucket.call_records.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.gateway.email}"
}

# Deploy targets only the gateway services; this bucket grant needs a manual apply.
resource "google_project_iam_custom_role" "call_record_deletion" {
  project     = var.project_id
  role_id     = "geGatewayCallRecordDeletion"
  title       = "GE gateway call record deletion"
  permissions = ["storage.objects.list", "storage.objects.get", "storage.objects.delete"]
}

resource "google_storage_bucket_iam_member" "worker_deletes_call_records" {
  for_each = toset(var.call_record_subscriber_members)
  bucket   = google_storage_bucket.call_records.name
  role     = google_project_iam_custom_role.call_record_deletion.id
  member   = each.value
}

data "google_storage_project_service_account" "gcs" {}

resource "google_pubsub_topic" "call_records" {
  name       = "${local.name}-call-records"
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "call_records" {
  for_each = var.event_deployments
  name     = "${google_pubsub_topic.call_records.name}-${each.key}"
  topic    = google_pubsub_topic.call_records.id
  # The worker commits its row before it acks; 60 s outlasts a slow commit.
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

# Per Google's Cloud Storage notification docs, the project's Cloud Storage service agent publishes.
resource "google_pubsub_topic_iam_member" "gcs_publishes_call_records" {
  topic  = google_pubsub_topic.call_records.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

# The worker builds its row from the notice's object metadata alone (JSON_API_V1 carries it).
resource "google_storage_notification" "call_records" {
  bucket             = google_storage_bucket.call_records.name
  payload_format     = "JSON_API_V1"
  topic              = google_pubsub_topic.call_records.id
  event_types        = ["OBJECT_FINALIZE"]
  object_name_prefix = "users/"
  depends_on         = [google_pubsub_topic_iam_member.gcs_publishes_call_records]
}

resource "google_pubsub_subscription_iam_member" "worker_consumes_call_records" {
  for_each = {
    for pair in setproduct(keys(google_pubsub_subscription.call_records), var.call_record_subscriber_members) :
    "${pair[0]}/${pair[1]}" => { subscription = google_pubsub_subscription.call_records[pair[0]].name, member = pair[1] }
  }
  subscription = each.value.subscription
  role         = "roles/pubsub.subscriber"
  member       = each.value.member
}
