mock_provider "google" {}

# A sandbox build's log lines reach the worker over Pub/Sub: one topic, and one pull subscription
# per deployment. The grants on both are in sandboxes.tftest.hcl, with every other.
variables {
  sandbox_project_id  = "sandboxes-test"
  project_id          = "app-test"
  api_service_account = "api@app-test.iam.gserviceaccount.com"
}

override_resource {
  target          = google_pubsub_topic.sandbox_build_logs
  override_during = plan
  values          = { id = "projects/sandboxes-test/topics/se-sandbox-build-logs" }
}

run "each_deployment_pulls_its_own_build_log_subscription" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for sub in google_pubsub_subscription.sandbox_build_logs : sub.name]) == toset(["se-sandbox-build-logs-prod", "se-sandbox-build-logs-staging"])
      && alltrue([
        for sub in google_pubsub_subscription.sandbox_build_logs :
        sub.topic == "projects/sandboxes-test/topics/se-sandbox-build-logs"
        && sub.message_retention_duration == "604800s"
        && sub.expiration_policy[0].ttl == ""
        && sub.ack_deadline_seconds == 60
      ])
    )
    error_message = "Two deployments get two subscriptions on one topic, kept 7 days and never expiring."
  }
}

run "production_pulls_its_build_log_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.sandbox_build_logs) == ["prod"]
    error_message = "Production's deployment name is prod, so prod has a subscription without a tfvars edit."
  }
}

# The whole filter is compared, so another log, a wider VM name or a looser marker fails.
run "the_sink_lets_out_only_marked_lines_of_builders" {
  command = plan

  assert {
    condition = google_logging_project_sink.sandbox_build_logs.filter == join(" AND ", [
      "resource.type=\"gce_instance\"",
      "logName=\"projects/sandboxes-test/logs/serialconsole.googleapis.com%2Fserial_port_1_output\"",
      "labels.\"compute.googleapis.com/resource_name\"=~\"^se-sbx-build-\"",
      "textPayload=~\"^se-build:\"",
    ])
    error_message = "The sink sends serial port 1 lines of se-sbx-build- machines that start with se-build:, and no other."
  }

  assert {
    condition = (
      google_logging_project_sink.sandbox_build_logs.destination == "pubsub.googleapis.com/projects/sandboxes-test/topics/se-sandbox-build-logs"
      && google_logging_project_sink.sandbox_build_logs.unique_writer_identity
    )
    error_message = "The sink writes to se-sandbox-build-logs with an identity of its own."
  }
}

# The patterns are taken from the sink's own filter. Terraform and Logging both use RE2, and a real
# serial entry's text is the bare console line, so ^ is the line's start (read 2026-12-25).
run "the_sinks_patterns_keep_boot_output_and_other_machines_out" {
  command = plan

  assert {
    condition = alltrue([
      for name, passes in {
        "se-sbx-build-9b0be000761cd78da5369998d7c9a292" = true
        "se-sbx-11864a5e8e9a7c6530e2e26e2039d60b"       = false
        "not-se-sbx-build-1"                            = false
      } :
      can(regex(regexall("resource_name\"=~\"([^\"]+)\"", google_logging_project_sink.sandbox_build_logs.filter)[0][0], name)) == passes
    ])
    error_message = "Only a builder's lines pass: not a sandbox's, and not a name that merely holds the prefix."
  }

  assert {
    condition = alltrue([
      for line, passes in {
        "se-build:Step 1/4 : FROM ubuntu"                                  = true
        "se-build:"                                                        = true
        "[   12.345678] se-build: in a kernel line"                        = false
        "google_metadata_script_runner: startup-script: se-build:echoed"   = false
        "curl .../instance/guest-attributes/se-build/status"               = false
        "Booting in us-east1-b, project sandboxes-test, no marker at all." = false
      } :
      can(regex(regexall("textPayload=~\"([^\"]+)\"", google_logging_project_sink.sandbox_build_logs.filter)[0][0], line)) == passes
    ])
    error_message = "A line passes only when it starts with se-build:, so boot output never leaves."
  }
}

run "the_app_is_told_each_build_log_subscription_by_its_full_name" {
  command = plan

  override_resource {
    target          = google_pubsub_subscription.sandbox_build_logs["prod"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/subscriptions/se-sandbox-build-logs-prod" }
  }

  assert {
    condition     = output.sandbox_build_log_subscriptions == { prod = "projects/sandboxes-test/subscriptions/se-sandbox-build-logs-prod" }
    error_message = "The output gives each deployment's subscription by its full name, which a reader in another project needs."
  }
}
