mock_provider "google" {}

# The two levels on what one sandbox VM sends out. Deploy passes each from a secret, so the
# numbers here are made up.
variables {
  sandbox_project_id  = "sandboxes-test"
  project_id          = "app-test"
  api_service_account = "api@app-test.iam.gserviceaccount.com"
  alert_email         = "ops@example.com"
}

# What Google would give at apply, set so a plan can be compared.
override_resource {
  target          = google_monitoring_notification_channel.sandbox_alerts
  override_during = plan
  values          = { id = "projects/sandboxes-test/notificationChannels/1" }
}

override_resource {
  target          = google_monitoring_notification_channel.sandbox_stop
  override_during = plan
  values          = { id = "projects/sandboxes-test/notificationChannels/2" }
}

override_resource {
  target          = google_pubsub_topic.sandbox_events
  override_during = plan
  values          = { id = "projects/sandboxes-test/topics/se-sandbox-events" }
}

override_data {
  target          = data.google_project.sandbox
  override_during = plan
  values          = { number = "123456789012" }
}

run "with_no_level_the_plan_holds_no_channel_and_no_policy" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = ""
    sandbox_egress_stop_bytes  = ""
  }

  assert {
    condition = (
      length(google_monitoring_notification_channel.sandbox_alerts) == 0
      && length(google_monitoring_notification_channel.sandbox_stop) == 0
      && length(google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events) == 0
      && length(data.google_project.sandbox) == 0
      && length(google_monitoring_alert_policy.sandbox_egress) == 0
    )
    error_message = "Unset levels create and read nothing at Google."
  }
}

run "with_only_the_alarm_level_one_policy_emails_about_each_sandbox_vm" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = "7"
    sandbox_egress_stop_bytes  = ""
  }

  assert {
    condition = (
      join(",", keys(google_monitoring_alert_policy.sandbox_egress)) == "alarm"
      && length(google_monitoring_notification_channel.sandbox_alerts) == 1
      && google_monitoring_notification_channel.sandbox_alerts[0].type == "email"
      && google_monitoring_notification_channel.sandbox_alerts[0].labels.email_address == "ops@example.com"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].notification_channels == tolist(["projects/sandboxes-test/notificationChannels/1"])
      && length(google_monitoring_notification_channel.sandbox_stop) == 0
      && length(google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events) == 0
      && length(data.google_project.sandbox) == 0
    )
    error_message = "An alarm level alone makes one email channel and one policy that uses it."
  }

  # The whole condition is compared, so a wider name, another window or a lost group fails.
  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].filter == join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"compute.googleapis.com/instance/network/sent_bytes_count\"",
        "metric.label.instance_name = starts_with(\"se-sbx-\")",
      ])
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].threshold_value == 7
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].duration == "0s"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "86400s"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].aggregations[0].cross_series_reducer == "REDUCE_SUM"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].aggregations[0].group_by_fields == tolist(["metric.label.instance_name", "resource.label.zone"])
    )
    error_message = "The policy sums one se-sbx- VM's sent bytes over 24 hours against the level."
  }

  # The stop level's additions stay off the email: it is sent once, under its old name.
  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress["alarm"].display_name == "Sandbox VM sending out a lot of data"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].user_labels == null
      && google_monitoring_alert_policy.sandbox_egress["alarm"].alert_strategy[0].auto_close == "86400s"
      && length(google_monitoring_alert_policy.sandbox_egress["alarm"].alert_strategy[0].notification_channel_strategy) == 0
    )
    error_message = "The email alarm has no label and no repeat."
  }

  # A stop or delete ends the sandbox and erases its disks, so the text names suspend.
  assert {
    condition = (
      strcontains(google_monitoring_alert_policy.sandbox_egress["alarm"].documentation[0].subject, "$${metric.label.instance_name}")
      && strcontains(
        google_monitoring_alert_policy.sandbox_egress["alarm"].documentation[0].content,
        "gcloud compute instances suspend $${metric.label.instance_name} --zone=$${resource.label.zone} --project=sandboxes-test",
      )
    )
    error_message = "The email names the VM and gives the command that suspends it."
  }
}

run "with_only_the_stop_level_one_policy_tells_the_events_topic_about_each_sandbox_vm" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = ""
    sandbox_egress_stop_bytes  = "11"
  }

  assert {
    condition = (
      join(",", keys(google_monitoring_alert_policy.sandbox_egress)) == "stop"
      && length(google_monitoring_notification_channel.sandbox_alerts) == 0
      && google_monitoring_notification_channel.sandbox_stop[0].type == "pubsub"
      && google_monitoring_notification_channel.sandbox_stop[0].labels.topic == "projects/sandboxes-test/topics/se-sandbox-events"
      && google_monitoring_alert_policy.sandbox_egress["stop"].notification_channels == tolist(["projects/sandboxes-test/notificationChannels/2"])
    )
    error_message = "A stop level alone makes one policy that publishes to the topic VM events use."
  }

  assert {
    condition = (
      google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events[0].topic == "se-sandbox-events"
      && google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events[0].role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events[0].member == "serviceAccount:service-123456789012@gcp-sa-monitoring-notification.iam.gserviceaccount.com"
    )
    error_message = "Google's notification account may publish to that topic."
  }

  # The worker tells this message by its label and finds the VM by its name, id and zone.
  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress["stop"].user_labels == tomap({ ge-action = "stop" })
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].filter == join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"compute.googleapis.com/instance/network/sent_bytes_count\"",
        "metric.label.instance_name = starts_with(\"se-sbx-\")",
      ])
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].threshold_value == 11
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "86400s"
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].aggregations[0].group_by_fields == tolist(["resource.label.instance_id", "metric.label.instance_name", "resource.label.zone"])
    )
    error_message = "The stop policy labels its message and keeps the VM's id."
  }

  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress["stop"].alert_strategy[0].auto_close == "86400s"
      && google_monitoring_alert_policy.sandbox_egress["stop"].alert_strategy[0].notification_channel_strategy[0].notification_channel_names == tolist(["projects/sandboxes-test/notificationChannels/2"])
      && google_monitoring_alert_policy.sandbox_egress["stop"].alert_strategy[0].notification_channel_strategy[0].renotify_interval == "1800s"
    )
    error_message = "Google sends the stop message again every 30 minutes while the incident is open."
  }
}

run "with_both_levels_there_is_one_policy_for_each" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = "7"
    sandbox_egress_stop_bytes  = "11"
  }

  assert {
    condition = (
      join(",", keys(google_monitoring_alert_policy.sandbox_egress)) == "alarm,stop"
      && google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].threshold_value == 7
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].threshold_value == 11
      && google_monitoring_alert_policy.sandbox_egress["alarm"].notification_channels == tolist(["projects/sandboxes-test/notificationChannels/1"])
      && google_monitoring_alert_policy.sandbox_egress["stop"].notification_channels == tolist(["projects/sandboxes-test/notificationChannels/2"])
      && length(google_monitoring_alert_policy.sandbox_egress["alarm"].alert_strategy[0].notification_channel_strategy) == 0
    )
    error_message = "Each level has its own policy, level and channel."
  }

  # What refers to the grant waits on it, and no assertion can read a run's dependencies.
  assert {
    condition     = !strcontains(file("${path.module}/alarms.tf"), "google_pubsub_topic_iam_member.monitoring_publishes_sandbox_events")
    error_message = "A grant that fails must not hold back the email alarm."
  }
}

# A secret pasted with its line break, or one that is only blanks.
run "a_level_pasted_with_a_line_break_is_read" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = "7\n"
    sandbox_egress_stop_bytes  = "11\n"
  }

  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress["alarm"].conditions[0].condition_threshold[0].threshold_value == 7
      && google_monitoring_alert_policy.sandbox_egress["stop"].conditions[0].condition_threshold[0].threshold_value == 11
    )
    error_message = "The blanks around a level are not part of it."
  }
}

run "a_level_of_blanks_is_no_level" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = " \n"
    sandbox_egress_stop_bytes  = " \n"
  }

  assert {
    condition     = length(google_monitoring_alert_policy.sandbox_egress) == 0
    error_message = "A level of blanks creates nothing at Google."
  }
}
