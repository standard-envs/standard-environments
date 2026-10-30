mock_provider "google" {}

# Batch job notifications reach the control plane over Pub/Sub: one topic, one pull
# subscription per deployment, and no identity on either beyond the two named here.
override_resource {
  target          = google_pubsub_topic.batch_events
  override_during = plan
  values          = { id = "projects/ge-test/topics/ge-batch-events" }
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

run "the_topic_needs_the_pubsub_api_this_root_enables" {
  command = plan

  assert {
    condition = (
      contains(keys(google_project_service.apis), "pubsub.googleapis.com")
      && google_pubsub_topic.batch_events.name == "ge-batch-events"
    )
    error_message = "ge-batch-events exists with pubsub.googleapis.com enabled by this root, so applying it alone works."
  }
}

run "each_deployment_pulls_its_own_subscription_on_the_one_topic" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for name, sub in google_pubsub_subscription.batch_events : sub.name]) == toset(["ge-batch-events-prod", "ge-batch-events-staging"])
      && alltrue([for sub in google_pubsub_subscription.batch_events : sub.topic == "projects/ge-test/topics/ge-batch-events"])
    )
    error_message = "Two deployments get two subscriptions named for them, both on ge-batch-events (R12)."
  }
}

run "production_pulls_its_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.batch_events) == ["prod"]
    error_message = "Production's deployment name is prod (GE_ENVIRONMENT_NAME), so prod has a subscription without a tfvars edit."
  }
}

run "a_subscription_keeps_unread_events_for_a_week_and_never_expires" {
  command = plan

  assert {
    condition = alltrue([
      for sub in google_pubsub_subscription.batch_events :
      sub.message_retention_duration == "604800s"
      && sub.expiration_policy[0].ttl == ""
      && sub.ack_deadline_seconds == 60
    ])
    error_message = "A stopped consumer resumes from up to 7 days of events, and an idle subscription is never deleted."
  }
}

run "the_worker_may_only_consume_the_subscriptions" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      length(google_pubsub_subscription_iam_member.worker_consumes_batch_events) == 2
      && alltrue([
        for grant in google_pubsub_subscription_iam_member.worker_consumes_batch_events :
        grant.role == "roles/pubsub.subscriber"
        && grant.member == "serviceAccount:ge-batch-worker@ge-test.iam.gserviceaccount.com"
      ])
    )
    error_message = "ge-batch-worker holds subscriber on every subscription and nothing else there."
  }

  assert {
    condition     = google_pubsub_topic_iam_member.batch_agent_publishes.member != "serviceAccount:ge-batch-worker@ge-test.iam.gserviceaccount.com"
    error_message = "The worker never publishes to the topic; only Batch does."
  }
}

run "only_the_batch_service_agent_publishes" {
  command = plan

  assert {
    condition = (
      google_pubsub_topic_iam_member.batch_agent_publishes.role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.batch_agent_publishes.member == "serviceAccount:service-123@gcp-sa-cloudbatch.iam.gserviceaccount.com"
      && google_pubsub_topic_iam_member.batch_agent_publishes.topic == "ge-batch-events"
    )
    error_message = "Batch's service agent, derived from the project number, is the one publisher (Google's Batch notification docs)."
  }
}

run "the_app_is_told_the_topic_and_subscriptions_by_name" {
  command = plan

  override_resource {
    target          = google_pubsub_subscription.batch_events["prod"]
    override_during = plan
    values          = { id = "projects/ge-test/subscriptions/ge-batch-events-prod" }
  }

  assert {
    condition = (
      output.batch_events_topic == "projects/ge-test/topics/ge-batch-events"
      && output.batch_events_subscriptions == { prod = "projects/ge-test/subscriptions/ge-batch-events-prod" }
    )
    error_message = "Outputs name the topic and each deployment's subscription for the app's settings."
  }
}
