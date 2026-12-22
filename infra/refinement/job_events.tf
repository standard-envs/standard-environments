# Batch reports each job's state here: pushed to the service, and pulled by each deployment's worker.
resource "google_pubsub_topic" "job_events" {
  name = "${local.name}-job-events"
}

# A job's own account must never publish: it could then report another job's state (TB14).
resource "google_pubsub_topic_iam_binding" "batch_publishes" {
  topic   = google_pubsub_topic.job_events.name
  role    = "roles/pubsub.publisher"
  members = ["serviceAccount:service-${data.google_project.this.number}@gcp-sa-cloudbatch.iam.gserviceaccount.com"]
}

resource "google_pubsub_subscription" "service" {
  name                       = "${google_pubsub_topic.job_events.name}-service"
  topic                      = google_pubsub_topic.job_events.id
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
  # Review note, finding shown invalid: signing needs no grant here. Pub/Sub's agent holds
  # getOpenIdToken through roles/pubsub.serviceAgent on the project (read live 2026-12-22).
  push_config {
    push_endpoint = "${google_cloud_run_v2_service.refinement.uri}/events/jobs"
    oidc_token {
      service_account_email = google_service_account.this["push"].email
      audience              = google_cloud_run_v2_service.refinement.uri
    }
  }
}

# Deadline and retention as gcpbatch/batch_events.tf, whose consumer this one follows.
resource "google_pubsub_subscription" "app" {
  for_each                   = var.event_deployments
  name                       = "${google_pubsub_topic.job_events.name}-${each.key}"
  topic                      = google_pubsub_topic.job_events.id
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

resource "google_pubsub_subscription_iam_member" "worker_consumes" {
  for_each     = google_pubsub_subscription.app
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.worker_member
}
