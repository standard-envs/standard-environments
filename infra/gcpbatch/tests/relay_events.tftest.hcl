mock_provider "google" {}

# Live-relay object writes reach the control plane over Pub/Sub: one notification on the
# Batch bucket's jobs/ prefix, one topic, one pull subscription per deployment, and no
# identity on either beyond the two named here. The bucket itself gains nothing.
override_resource {
  target          = google_pubsub_topic.relay_events
  override_during = plan
  values          = { id = "projects/ge-test/topics/ge-batch-relay-events" }
}

override_resource {
  target          = google_service_account.worker
  override_during = plan
  values = {
    email = "ge-batch-worker@ge-test.iam.gserviceaccount.com"
    name  = "projects/ge-test/serviceAccounts/ge-batch-worker@ge-test.iam.gserviceaccount.com"
  }
}

override_data {
  target = data.google_project.this
  values = { number = "123" }
}

override_data {
  target = data.google_storage_project_service_account.gcs
  values = { email_address = "service-123@gs-project-accounts.iam.gserviceaccount.com" }
}

run "the_notification_observes_only_object_finalize_under_jobs" {
  command = plan

  assert {
    condition = (
      google_storage_notification.relay_objects.bucket == google_storage_bucket.batch.name
      && google_storage_notification.relay_objects.object_name_prefix == "jobs/"
      && google_storage_notification.relay_objects.event_types == toset(["OBJECT_FINALIZE"])
      && google_storage_notification.relay_objects.payload_format == "JSON_API_V1"
      && google_storage_notification.relay_objects.topic == "projects/ge-test/topics/ge-batch-relay-events"
    )
    error_message = "One OBJECT_FINALIZE notification on jobs/ in the Batch bucket, in the recorded JSON_API_V1 format, to ge-batch-relay-events."
  }
}

run "each_deployment_pulls_its_own_subscription_on_the_one_topic" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for name, sub in google_pubsub_subscription.relay_events : sub.name]) == toset(["ge-batch-relay-events-prod", "ge-batch-relay-events-staging"])
      && alltrue([for sub in google_pubsub_subscription.relay_events : sub.topic == "projects/ge-test/topics/ge-batch-relay-events"])
    )
    error_message = "Two deployments get two subscriptions named for them, both on ge-batch-relay-events."
  }
}

run "production_pulls_its_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.relay_events) == ["prod"]
    error_message = "Production's deployment name is prod, so prod has a subscription without a tfvars edit."
  }
}

run "only_the_storage_service_agent_publishes_and_only_the_worker_subscribes" {
  command = plan

  assert {
    condition = (
      google_pubsub_topic_iam_member.gcs_publishes_relay_events.role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.gcs_publishes_relay_events.member == "serviceAccount:service-123@gs-project-accounts.iam.gserviceaccount.com"
      && alltrue([for m in google_pubsub_subscription_iam_member.worker_consumes_relay_events : m.role == "roles/pubsub.subscriber" && m.member == "serviceAccount:ge-batch-worker@ge-test.iam.gserviceaccount.com"])
    )
    error_message = "The Cloud Storage service agent is the one publisher and the worker account the one subscriber."
  }
}

run "the_bucket_gains_no_lifecycle_rule_and_keeps_its_soft_delete_window" {
  command = plan

  assert {
    condition = (
      length(google_storage_bucket.batch.lifecycle_rule) == 0
      && google_storage_bucket.batch.soft_delete_policy[0].retention_duration_seconds == 7776000
    )
    error_message = "Storage rule 2: the notification only observes jobs/; no lifecycle rule is added and the 90-day soft delete stays."
  }
}
