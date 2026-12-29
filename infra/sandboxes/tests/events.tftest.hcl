mock_provider "google" {}

# Google's log entries about sandbox VMs reach the worker over Pub/Sub: one topic, and one pull
# subscription per deployment. The grants on both are in sandboxes.tftest.hcl, with every other.
variables {
  sandbox_project_id  = "sandboxes-test"
  project_id          = "app-test"
  api_service_account = "api@app-test.iam.gserviceaccount.com"
}

override_resource {
  target          = google_pubsub_topic.sandbox_events
  override_during = plan
  values          = { id = "projects/sandboxes-test/topics/se-sandbox-events" }
}

run "each_deployment_pulls_its_own_subscription_on_the_one_topic" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for sub in google_pubsub_subscription.sandbox_events : sub.name]) == toset(["se-sandbox-events-prod", "se-sandbox-events-staging"])
      && alltrue([
        for sub in google_pubsub_subscription.sandbox_events :
        sub.topic == "projects/sandboxes-test/topics/se-sandbox-events"
        && sub.message_retention_duration == "604800s"
        && sub.expiration_policy[0].ttl == ""
        && sub.ack_deadline_seconds == 60
      ])
    )
    error_message = "Two deployments get two subscriptions on one topic, kept 7 days and never expiring."
  }
}

run "production_pulls_its_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.sandbox_events) == ["prod"]
    error_message = "Production's deployment name is prod, so prod has a subscription without a tfvars edit."
  }
}

run "the_host_bake_has_its_own_pull_subscription_on_the_sandbox_topic" {
  command = plan

  variables {
    event_deployments = ["host-bake"]
  }

  override_resource {
    target          = google_pubsub_subscription.bake_events
    override_during = plan
    values          = { id = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events" }
  }

  assert {
    condition = (
      google_pubsub_subscription.bake_events.name == "se-sandbox-host-bake-events"
      && google_pubsub_subscription.bake_events.name != google_pubsub_subscription.sandbox_events["host-bake"].name
      && google_pubsub_subscription.bake_events.topic == "projects/sandboxes-test/topics/se-sandbox-events"
      && length(google_pubsub_subscription.bake_events.push_config) == 0
      && google_pubsub_subscription.bake_events.ack_deadline_seconds == 60
      && google_pubsub_subscription.bake_events.message_retention_duration == "604800s"
      && google_pubsub_subscription.bake_events.expiration_policy[0].ttl == ""
      && output.sandbox_bake_events_subscription == "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      && google_pubsub_subscription_iam_member.deployer_reads_bake_events.subscription == "se-sandbox-host-bake-events"
      && google_pubsub_subscription_iam_member.deployer_reads_bake_events.role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.deployer_reads_bake_events.member == "serviceAccount:deployer@app-test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.baker_reads_bake_events.subscription == "se-sandbox-host-bake-events"
      && google_pubsub_subscription_iam_member.baker_reads_bake_events.role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.baker_reads_bake_events.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
    )
    error_message = "Deploy and the baker receive the full name of a permanent pull subscription on the sandbox topic, separate from application deployment subscriptions."
  }
}

# The whole filter is compared, so a wider name, another log or a start entry fails.
run "the_sink_routes_only_what_ends_or_starts_a_sandbox_vm" {
  command = plan

  assert {
    condition = google_logging_project_sink.sandbox_events.filter == join(" AND ", [
      "resource.type=\"gce_instance\"",
      "protoPayload.resourceName:\"/instances/se-sbx-\"",
      join(" OR ", [
        "((logName=\"projects/sandboxes-test/logs/cloudaudit.googleapis.com%2Factivity\" AND operation.last=true AND protoPayload.methodName=~\"^(v1|beta|alpha)[.]compute[.]instances[.](insert|stop|delete)$\")",
        "(logName=\"projects/sandboxes-test/logs/cloudaudit.googleapis.com%2Fsystem_event\" AND protoPayload.methodName=~\"^compute[.]instances[.](deferredStop|guestTerminate|hostError|preempted)$\"))",
      ]),
    ])
    error_message = "The sink sends the entry that ends an insert, stop or delete, and four system events, for VMs named se-sbx- only."
  }

  assert {
    condition = (
      google_logging_project_sink.sandbox_events.destination == "pubsub.googleapis.com/projects/sandboxes-test/topics/se-sandbox-events"
      && google_logging_project_sink.sandbox_events.unique_writer_identity
    )
    error_message = "The sink writes to se-sandbox-events with an identity of its own."
  }
}

# The patterns are taken from the sink's own filter. Terraform and Logging both use RE2.
run "the_sink_takes_any_api_version_and_no_other_method" {
  command = plan

  assert {
    condition = alltrue([
      for method in [
        "v1.compute.instances.insert", "v1.compute.instances.stop", "v1.compute.instances.delete",
        "beta.compute.instances.stop", "alpha.compute.instances.delete",
        "compute.instances.deferredStop", "compute.instances.guestTerminate", "compute.instances.hostError", "compute.instances.preempted",
      ] :
      anytrue([
        for found in regexall("methodName=~\"([^\"]+)\"", google_logging_project_sink.sandbox_events.filter) :
        can(regex(found[0], method))
      ])
    ])
    error_message = "A stop from Google's console may use another API version than ours, and one we miss leaves a dead sandbox shown as running."
  }

  assert {
    condition = length(regexall("methodName=~\"([^\"]+)\"", google_logging_project_sink.sandbox_events.filter)) == 2 && alltrue([
      for method in [
        "v1.compute.instances.setLabels", "beta.compute.instances.setMetadata", "v1.compute.instances.start",
        "v1.compute.instances.stopLater", "v1.compute.disks.delete", "v1.compute.regionInstances.bulkInsert",
        "compute.instances.migrateOnHostMaintenance", "compute.instances.repair.deleteInstance",
      ] :
      !anytrue([
        for found in regexall("methodName=~\"([^\"]+)\"", google_logging_project_sink.sandbox_events.filter) :
        can(regex(found[0], method))
      ])
    ])
    error_message = "No other method reaches the topic."
  }
}

run "the_app_is_told_each_subscription_by_its_full_name" {
  command = plan

  override_resource {
    target          = google_pubsub_subscription.sandbox_events["prod"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod" }
  }

  assert {
    condition     = output.sandbox_events_subscriptions == { prod = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod" }
    error_message = "The output gives each deployment's subscription by its full name, which a reader in another project needs."
  }
}
