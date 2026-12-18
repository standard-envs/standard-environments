mock_provider "google" {}

override_data {
  target = data.google_project.this
  values = { number = "123" }
}

run "existing_signers_opt_in_without_a_new_host" {
  command = plan
  # poc.auto.tfvars names ge-dev-temporal; this run checks the empty opt-in on its own.
  # A run asserting that tfvars entry would only restate it; the signer's start-up
  # preflight (runner_build_events.subscription_path) is what fails when it is missing.
  variables {
    runner_build_event_instances = {}
  }
  assert {
    condition = (
      length(google_pubsub_topic.runner_build_events) == 0
      && length(google_pubsub_subscription.runner_build_events) == 0
      && length(google_pubsub_topic.runner_build_recovery) == 0
      && length(google_pubsub_subscription.runner_build_recovery) == 0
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
        build_service_account      = "build@test.iam.gserviceaccount.com"
        deployment                 = "prod"
      }
      signer-staging = {
        controller_service_account = "staging@test.iam.gserviceaccount.com"
        build_service_account      = "staging-build@test.iam.gserviceaccount.com"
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
  override_resource {
    target          = google_pubsub_topic.runner_build_events["ge-dev-temporal"]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/ge-runner-build-events-ge-dev-temporal" }
  }
  override_resource {
    target          = google_pubsub_topic.runner_build_events["signer-staging"]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/ge-runner-build-events-signer-staging" }
  }
  override_resource {
    target          = google_pubsub_topic.runner_build_recovery[0]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/ge-runner-build-recovery" }
  }
  override_resource {
    target          = google_service_account.worker
    override_during = plan
    values = {
      email = "worker@test.iam.gserviceaccount.com"
      name  = "projects/general-envs-poc-20260824/serviceAccounts/worker@test.iam.gserviceaccount.com"
    }
  }
  assert {
    condition = (
      alltrue([for host, topic in google_pubsub_topic.runner_build_events :
        topic.name == "ge-runner-build-events-${host}"
        && google_pubsub_subscription.runner_build_events[host].topic == topic.id
      ])
      && toset([for sub in google_pubsub_subscription.runner_build_events : sub.name]) == toset(["ge-runner-build-events-ge-dev-temporal", "ge-runner-build-events-signer-staging"])
      && google_pubsub_topic.runner_build_recovery[0].name == "ge-runner-build-recovery"
      && toset([for sub in google_pubsub_subscription.runner_build_recovery : sub.name]) == toset(["ge-runner-build-events-ge-dev-temporal-recovery", "ge-runner-build-events-signer-staging-recovery"])
      && alltrue([for sub in google_pubsub_subscription.runner_build_recovery :
        sub.topic == google_pubsub_topic.runner_build_recovery[0].id && sub.message_retention_duration == "604800s" && sub.expiration_policy[0].ttl == "" && sub.ack_deadline_seconds == 60
      ])
      && alltrue([for sub in google_pubsub_subscription.runner_build_events :
        sub.message_retention_duration == "604800s" && sub.expiration_policy[0].ttl == "" && sub.ack_deadline_seconds == 60
      ])
    )
    error_message = "Each host receives its own build notices, with seven-day durable retention."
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
      && alltrue([for host, instance in var.runner_build_event_instances :
        google_pubsub_subscription_iam_member.runner_recovery_consumer[host].member == "serviceAccount:${instance.controller_service_account}"
        && google_pubsub_subscription_iam_member.runner_recovery_consumer[host].subscription == "ge-runner-build-events-${host}-recovery"
        && google_pubsub_subscription_iam_member.runner_recovery_consumer[host].role == "roles/pubsub.subscriber"
        && google_pubsub_subscription_iam_member.runner_recovery_metadata[host].member == "serviceAccount:${instance.controller_service_account}"
        && google_pubsub_subscription_iam_member.runner_recovery_metadata[host].subscription == "ge-runner-build-events-${host}-recovery"
        && google_pubsub_subscription_iam_member.runner_recovery_metadata[host].role == google_project_iam_custom_role.runner_build_event_metadata[0].name
      ])
    )
    error_message = "Controllers consume and preflight only their host's subscription."
  }
  assert {
    condition = (
      alltrue([for host, grant in google_pubsub_topic_iam_member.cloud_build_publishes_events :
        grant.member == "serviceAccount:service-123@gcp-sa-cloudbuild.iam.gserviceaccount.com"
        && grant.role == "roles/pubsub.publisher"
        && grant.topic == google_pubsub_topic.runner_build_events[host].name
      ])
      && alltrue([for host, instance in var.runner_build_event_instances :
        google_pubsub_topic_iam_member.runner_build_publishes_events[host].member == "serviceAccount:${instance.build_service_account}"
        && google_pubsub_topic_iam_member.runner_build_publishes_events[host].role == "roles/pubsub.publisher"
        && google_pubsub_topic_iam_member.runner_build_publishes_events[host].topic == google_pubsub_topic.runner_build_events[host].name
      ])
      && google_pubsub_topic_iam_member.worker_reconciles_runner_builds[0].role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.worker_reconciles_runner_builds[0].topic == "ge-runner-build-recovery"
      && google_pubsub_topic_iam_member.worker_reconciles_runner_builds[0].member == "serviceAccount:worker@test.iam.gserviceaccount.com"
    )
    error_message = "Cloud Build publishes state; the existing worker publishes only recovery hints."
  }
}

run "custom_prefix_routes_each_host_and_recovery_subscription" {
  command = plan
  variables {
    runner_build_events_subscription_prefix = "custom-runner-events"
    runner_build_event_instances = {
      signer-one = {
        controller_service_account = "one@test.iam.gserviceaccount.com"
        build_service_account      = "one-build@test.iam.gserviceaccount.com"
        deployment                 = "prod"
      }
      signer-two = {
        controller_service_account = "two@test.iam.gserviceaccount.com"
        build_service_account      = "two-build@test.iam.gserviceaccount.com"
        deployment                 = "staging"
      }
    }
  }
  override_resource {
    target          = google_pubsub_topic.runner_build_events["signer-one"]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/custom-runner-events-signer-one" }
  }
  override_resource {
    target          = google_pubsub_topic.runner_build_events["signer-two"]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/custom-runner-events-signer-two" }
  }
  override_resource {
    target          = google_pubsub_topic.runner_build_recovery[0]
    override_during = plan
    values          = { id = "projects/general-envs-poc-20260824/topics/ge-runner-build-recovery" }
  }
  assert {
    condition = (
      length(google_pubsub_topic.runner_build_events) == 2
      && length(google_pubsub_subscription.runner_build_events) == 2
      && length(google_pubsub_subscription.runner_build_recovery) == 2
      && alltrue([for host, topic in google_pubsub_topic.runner_build_events :
        topic.name == "custom-runner-events-${host}"
        && google_pubsub_subscription.runner_build_events[host].name == "custom-runner-events-${host}"
        && google_pubsub_subscription.runner_build_events[host].topic == topic.id
        && google_pubsub_subscription.runner_build_recovery[host].name == "custom-runner-events-${host}-recovery"
        && google_pubsub_subscription.runner_build_recovery[host].topic == google_pubsub_topic.runner_build_recovery[0].id
        && google_pubsub_subscription_iam_member.runner_build_consumer[host].subscription == "custom-runner-events-${host}"
        && google_pubsub_subscription_iam_member.runner_build_metadata[host].subscription == "custom-runner-events-${host}"
        && google_pubsub_subscription_iam_member.runner_recovery_consumer[host].subscription == "custom-runner-events-${host}-recovery"
        && google_pubsub_subscription_iam_member.runner_recovery_metadata[host].subscription == "custom-runner-events-${host}-recovery"
      ])
      && google_pubsub_topic.runner_build_recovery[0].name == "ge-runner-build-recovery"
    )
    error_message = "The configured prefix names each host topic, both subscriptions and their controller grants."
  }
}
