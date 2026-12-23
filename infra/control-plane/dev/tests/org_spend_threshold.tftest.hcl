mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_monitoring_notification_channel.alerts
  override_during = plan
  values = {
    id = "projects/test/notificationChannels/ops"
  }
}

run "spend_crossings_open_one_incident_per_key_and_email_the_operator" {
  command = plan

  variables {
    alert_email = "ops@example.com"
  }

  assert {
    # The quote right before `]` fails a filter that names a logger, as the first one did.
    condition = (
      toset(keys(google_logging_metric.org_spend_threshold["ge-dev-main"].label_extractors)) == toset(["month", "organization", "threshold"])
      && strcontains(google_logging_metric.org_spend_threshold["ge-dev-main"].filter, "WARNING")
      && strcontains(google_logging_metric.org_spend_threshold["ge-dev-main"].filter, "jsonPayload.message:\"] org spend threshold crossed month=\"")
      && strcontains(google_monitoring_alert_policy.org_spend_threshold["ge-dev-main"].conditions[0].condition_threshold[0].filter, "logging.googleapis.com/user/ge/org_spend_threshold")
      && google_monitoring_alert_policy.org_spend_threshold["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].cross_series_reducer == null
      && google_monitoring_alert_policy.org_spend_threshold["ge-dev-main"].alert_strategy[0].notification_prompts == tolist(["OPENED"])
      && google_monitoring_alert_policy.org_spend_threshold["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
    )
    error_message = "Spend crossings must keep separate series and email the operator only on opening."
  }
}
