mock_provider "google" {}

# The alarm on what one sandbox VM sends out. Deploy passes its level from a secret, so the
# number here is made up.
variables {
  sandbox_project_id  = "sandboxes-test"
  project_id          = "app-test"
  api_service_account = "api@app-test.iam.gserviceaccount.com"
  alert_email         = "ops@example.com"
}

run "with_no_level_the_plan_holds_no_channel_and_no_policy" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = ""
  }

  assert {
    condition = (
      length(google_monitoring_notification_channel.sandbox_alerts) == 0
      && length(google_monitoring_alert_policy.sandbox_egress) == 0
    )
    error_message = "An unset level creates nothing at Google."
  }
}

run "with_a_level_one_policy_emails_about_each_sandbox_vm" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = "7"
  }

  override_resource {
    target          = google_monitoring_notification_channel.sandbox_alerts
    override_during = plan
    values          = { id = "projects/sandboxes-test/notificationChannels/1" }
  }

  assert {
    condition = (
      length(google_monitoring_notification_channel.sandbox_alerts) == 1
      && google_monitoring_notification_channel.sandbox_alerts[0].type == "email"
      && google_monitoring_notification_channel.sandbox_alerts[0].labels.email_address == "ops@example.com"
      && length(google_monitoring_alert_policy.sandbox_egress) == 1
      && google_monitoring_alert_policy.sandbox_egress[0].notification_channels == tolist(["projects/sandboxes-test/notificationChannels/1"])
    )
    error_message = "A set level makes one email channel and one policy that uses it."
  }

  # The whole condition is compared, so a wider name, another window or a lost group fails.
  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].filter == join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"compute.googleapis.com/instance/network/sent_bytes_count\"",
        "metric.label.instance_name = starts_with(\"se-sbx-\")",
      ])
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].threshold_value == 7
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].duration == "0s"
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "86400s"
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].aggregations[0].cross_series_reducer == "REDUCE_SUM"
      && google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].aggregations[0].group_by_fields == tolist(["metric.label.instance_name", "resource.label.zone"])
    )
    error_message = "The policy sums one se-sbx- VM's sent bytes over 24 hours against the level."
  }

  # A stop or delete ends the sandbox and erases its disks, so the text names suspend.
  assert {
    condition = (
      strcontains(google_monitoring_alert_policy.sandbox_egress[0].documentation[0].subject, "$${metric.label.instance_name}")
      && strcontains(
        google_monitoring_alert_policy.sandbox_egress[0].documentation[0].content,
        "gcloud compute instances suspend $${metric.label.instance_name} --zone=$${resource.label.zone} --project=sandboxes-test",
      )
    )
    error_message = "The email names the VM and gives the command that suspends it."
  }
}

# A secret pasted with its line break, or one that is only blanks.
run "a_level_pasted_with_a_line_break_is_read" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = "7\n"
  }

  assert {
    condition     = google_monitoring_alert_policy.sandbox_egress[0].conditions[0].condition_threshold[0].threshold_value == 7
    error_message = "The blanks around a level are not part of it."
  }
}

run "a_level_of_blanks_is_no_level" {
  command = plan

  variables {
    sandbox_egress_alarm_bytes = " \n"
  }

  assert {
    condition     = length(google_monitoring_alert_policy.sandbox_egress) == 0
    error_message = "A level of blanks creates nothing at Google."
  }
}
