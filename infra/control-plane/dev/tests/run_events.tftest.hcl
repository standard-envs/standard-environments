mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
  }
}

override_resource {
  target          = google_service_account.plugin_run
  override_during = plan
  values = {
    email = "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-plugin-run@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.deployer
  override_during = plan
  values = {
    email = "ge-dev-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-deployer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_pubsub_topic.run_events
  override_during = plan
  values          = { id = "projects/general-envs-poc-20260824/topics/ge-run-events" }
}

override_resource {
  target          = google_logging_project_sink.run_events
  override_during = plan
  values          = { writer_identity = "serviceAccount:service-run-events@gcp-sa-logging.iam.gserviceaccount.com" }
}

# Plugin runs and Task QA both execute in ge-plugin-run; its completion entry wakes their rows.
run "the_topic_needs_the_pubsub_api_this_root_enables" {
  command = plan

  assert {
    condition = (
      contains(keys(google_project_service.required), "pubsub.googleapis.com")
      && google_pubsub_topic.run_events.name == "ge-run-events"
    )
    error_message = "ge-run-events exists with pubsub.googleapis.com enabled by this root's one API registry."
  }
}

run "each_deployment_pulls_its_own_run_events_subscription" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for name, sub in google_pubsub_subscription.run_events : sub.name]) == toset(["ge-run-events-prod", "ge-run-events-staging"])
      && alltrue([
        for sub in google_pubsub_subscription.run_events :
        sub.topic == "projects/general-envs-poc-20260824/topics/ge-run-events"
        && sub.message_retention_duration == "604800s"
        && sub.expiration_policy[0].ttl == ""
        && sub.ack_deadline_seconds == 60
      ])
    )
    error_message = "Two deployments get two subscriptions on one topic, kept 7 days and never expiring (R12)."
  }
}

run "production_pulls_its_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.run_events) == ["prod"]
    error_message = "Production's deployment name is prod, so prod has a subscription without a tfvars edit."
  }
}

run "the_sink_routes_only_plugin_and_search_completions" {
  command = plan

  assert {
    condition = (
      google_logging_project_sink.run_events.destination == "pubsub.googleapis.com/projects/general-envs-poc-20260824/topics/ge-run-events"
      && google_logging_project_sink.run_events.unique_writer_identity
      && strcontains(google_logging_project_sink.run_events.filter, "logName=\"projects/general-envs-poc-20260824/logs/cloudaudit.googleapis.com%2Fsystem_event\"")
      && strcontains(google_logging_project_sink.run_events.filter, "resource.type=\"cloud_run_job\"")
      && strcontains(google_logging_project_sink.run_events.filter, "(resource.labels.job_name=\"ge-plugin-run\" OR resource.labels.job_name=\"ge-search-v2-build\")")
      && length(regexall("resource.labels.job_name=", google_logging_project_sink.run_events.filter)) == 2
      && strcontains(google_logging_project_sink.run_events.filter, "protoPayload.methodName=\"/Jobs.RunJob\"")
    )
    error_message = "The sink must restrict both job names to RunJob system events."
  }
}

run "only_plugin_completions_without_main_vm" {
  command = plan
  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }
  assert {
    condition = (
      strcontains(google_logging_project_sink.run_events.filter, "resource.labels.job_name=\"ge-plugin-run\"")
      && length(regexall("resource.labels.job_name=", google_logging_project_sink.run_events.filter)) == 1
      && !strcontains(google_logging_project_sink.run_events.filter, "ge-search-v2-build")
    )
    error_message = "Without the main VM the sink must still select just the plugin job."
  }
}

run "the_sink_publishes_and_the_worker_consumes_nothing_else" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      google_pubsub_topic_iam_member.sink_publishes_run_events.role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.sink_publishes_run_events.member == "serviceAccount:service-run-events@gcp-sa-logging.iam.gserviceaccount.com"
      && google_pubsub_topic_iam_member.sink_publishes_run_events.topic == "ge-run-events"
    )
    error_message = "The sink's writer identity holds publisher on the run-events topic."
  }

  assert {
    condition = (
      length(google_pubsub_subscription_iam_member.worker_consumes_run_events) == 2
      && alltrue([
        for grant in google_pubsub_subscription_iam_member.worker_consumes_run_events :
        grant.role == "roles/pubsub.subscriber"
        && grant.member == "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"
      ])
    )
    error_message = "ge-batch-worker holds subscriber on every run-events subscription and nothing else there."
  }
}

run "a_missed_event_emails_the_operator" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  assert {
    condition = (
      strcontains(google_logging_metric.missed_events["ge-dev-main"].filter, "batch event missed")
      && strcontains(google_logging_metric.missed_events["ge-dev-main"].filter, "cloud run event missed")
    )
    error_message = "The metric counts the worker's `batch event missed` and `cloud run event missed` lines."
  }

  assert {
    condition = (
      strcontains(google_monitoring_alert_policy.missed_events["ge-dev-main"].conditions[0].condition_threshold[0].filter, "logging.googleapis.com/user/${google_logging_metric.missed_events["ge-dev-main"].name}")
      && google_monitoring_alert_policy.missed_events["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.missed_events["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 0
      && google_monitoring_alert_policy.missed_events["ge-dev-main"].conditions[0].condition_threshold[0].duration == "0s"
      && length(google_monitoring_alert_policy.missed_events["ge-dev-main"].notification_channels) == 1
    )
    error_message = "Any occurrence of a missed event emails the alert channel."
  }
}

run "no_missed_event_alert_without_the_main_vm" {
  command = plan

  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }

  assert {
    condition     = length(google_logging_metric.missed_events) == 0 && length(google_monitoring_alert_policy.missed_events) == 0
    error_message = "The missed-event alert exists only with the main VM, like the other worker-log alerts."
  }
}
