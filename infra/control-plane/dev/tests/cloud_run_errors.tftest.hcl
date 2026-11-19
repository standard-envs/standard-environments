mock_provider "google" {}

override_resource {
  target          = google_monitoring_notification_channel.alerts
  override_during = plan
  values = {
    id = "projects/test/notificationChannels/ops"
  }
}

run "error_and_above_lines_from_cloud_run_services_and_jobs_reach_the_operator" {
  command = plan

  variables {
    alert_email = "ops@example.com"
  }

  override_resource {
    target          = google_monitoring_notification_channel.alerts
    override_during = plan
    values = {
      id = "projects/test/notificationChannels/ops"
    }
  }

  assert {
    condition = (
      google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
      && google_monitoring_notification_channel.alerts["primary"].labels.email_address == "ops@example.com"
      && strcontains(google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "resource.type=\"cloud_run_revision\" AND severity>=ERROR")
      && strcontains(google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "resource.type=\"cloud_run_job\" AND severity>=ERROR")
      && google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].alert_strategy[0].notification_rate_limit[0].period == "300s"
    )
    error_message = "ERROR-and-above Cloud Run lines email the operator, one notification per 5 minutes."
  }

  assert {
    condition = (
      !strcontains(google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "WARNING")
      && !strcontains(google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "INFO")
      && !strcontains(google_monitoring_alert_policy.cloud_run_errors["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "DEBUG")
    )
    error_message = "The filter stops at ERROR, so warnings, info and debug lines do not page."
  }
}
