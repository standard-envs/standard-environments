mock_provider "google" {}

override_data {
  target = data.google_project.this
  values = { number = "123" }
}

run "existing_signers_opt_in_without_a_new_host" {
  command = plan
  assert {
    condition = (
      length(google_pubsub_topic.runner_build_events) == 0
      && length(google_pubsub_subscription.runner_build_events) == 0
    )
    error_message = "No signer event resources are created until existing instances are named."
  }
}

run "each_existing_host_has_a_durable_subscription_and_narrow_iam" {
  command = plan
  variables {
    runner_build_event_instances = {
      ge-dev-temporal = {
        controller_service_account = "controller@test.iam.gserviceaccount.com"
        deployment                 = "prod"
      }
      signer-staging = {
        controller_service_account = "staging@test.iam.gserviceaccount.com"
        deployment                 = "staging"
      }
    }
  }
  override_resource {
    target          = google_project_iam_custom_role.runner_build_event_metadata[0]
    override_during = plan
    values = {
      name = "projects/general-envs-poc-20260824/roles/geRunnerBuildEventMetadata"
    }
  }
  assert {
    condition = (
      google_pubsub_topic.runner_build_events[0].name == "cloud-builds"
      && toset([for sub in google_pubsub_subscription.runner_build_events : sub.name]) == toset(["ge-runner-build-events-ge-dev-temporal", "ge-runner-build-events-signer-staging"])
      && alltrue([for sub in google_pubsub_subscription.runner_build_events :
        sub.message_retention_duration == "604800s" && sub.expiration_policy[0].ttl == "" && sub.ack_deadline_seconds == 60
      ])
    )
    error_message = "Each host receives every build notice independently, with seven-day durable retention."
  }
  assert {
    condition = (
      google_pubsub_subscription_iam_member.runner_build_consumer["ge-dev-temporal"].member == "serviceAccount:controller@test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.runner_build_consumer["ge-dev-temporal"].role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.runner_build_consumer["ge-dev-temporal"].subscription == "ge-runner-build-events-ge-dev-temporal"
      && google_project_iam_custom_role.runner_build_event_metadata[0].permissions == toset(["pubsub.subscriptions.get"])
      && google_pubsub_subscription_iam_member.runner_build_metadata["ge-dev-temporal"].subscription == "ge-runner-build-events-ge-dev-temporal"
      && google_pubsub_subscription_iam_member.runner_build_consumer["signer-staging"].member == "serviceAccount:staging@test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.runner_build_consumer["signer-staging"].role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.runner_build_consumer["signer-staging"].subscription == "ge-runner-build-events-signer-staging"
      && google_pubsub_subscription_iam_member.runner_build_metadata["signer-staging"].member == "serviceAccount:staging@test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.runner_build_metadata["signer-staging"].role == google_project_iam_custom_role.runner_build_event_metadata[0].name
      && google_pubsub_subscription_iam_member.runner_build_metadata["signer-staging"].subscription == "ge-runner-build-events-signer-staging"
    )
    error_message = "Controllers consume and preflight only their host's subscription."
  }
  assert {
    condition = (
      google_pubsub_topic_iam_member.cloud_build_publishes_events[0].member == "serviceAccount:service-123@gcp-sa-cloudbuild.iam.gserviceaccount.com"
      && google_pubsub_topic_iam_member.cloud_build_publishes_events[0].role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.worker_reconciles_runner_builds[0].role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.worker_reconciles_runner_builds[0].topic == "cloud-builds"
    )
    error_message = "Cloud Build publishes state; the existing worker publishes only recovery hints."
  }
}
