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
  target          = google_service_account.deployer
  override_during = plan
  values = {
    email = "ge-dev-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-deployer@test.iam.gserviceaccount.com"
  }
}

run "the_job_runs_one_pass_and_keeps_its_released_image" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_job.billing["ge-dev-main"].template[0].task_count == 1
      && google_cloud_run_v2_job.billing["ge-dev-main"].template[0].template[0].max_retries == 0
      && google_cloud_run_v2_job.billing["ge-dev-main"].template[0].template[0].timeout == "21600s"
    )
    error_message = "A pass is one task, never retried, and ends within one schedule period."
  }

  assert {
    condition = (
      google_cloud_run_v2_job.billing["ge-dev-main"].template[0].template[0].containers[0].command
      == tolist(["python", "-m", "ge_worker.billing_job"])
    )
    error_message = "The job runs the billing pass."
  }

  assert {
    condition = contains(
      google_cloud_run_v2_job.billing["ge-dev-main"].template[0].template[0].containers[0].env[*].name,
      "GE_WORKER_BILLING_EXPORT_TABLE",
    )
    error_message = "The job names the export table it imports."
  }
}

run "a_failed_or_timed_out_pass_reaches_the_operator" {
  command = plan

  # Review note: as every "reaches the operator" run in main_vm.tftest.hcl; the tfvars value has its own run.
  variables {
    alert_email = "ops@example.com"
  }

  # The mock leaves a channel id unknown at plan, so give it one to compare against.
  override_resource {
    target          = google_monitoring_notification_channel.alerts
    override_during = plan
    values = {
      id = "projects/test/notificationChannels/ops"
    }
  }

  assert {
    condition = (
      google_monitoring_alert_policy.billing_failures["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
      && google_monitoring_notification_channel.alerts["primary"].labels.email_address == "ops@example.com"
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].filter == "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"ge-billing\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.label.result = \"failed\""
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 0
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].duration == "0s"
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "300s"
      && google_monitoring_alert_policy.billing_failures["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
    )
    error_message = "Cloud Run counts a timed-out execution as failed, so one failed execution of either kind emails the operator."
  }
}

run "the_schedule_runs_daily" {
  command = plan

  assert {
    condition     = google_cloud_scheduler_job.billing["ge-dev-main"].schedule == "30 0 * * *"
    error_message = "The billing pass runs daily at 00:30 UTC."
  }
}

run "the_deployer_sets_the_image" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_job_iam_member.deployer_updates_billing_job["ge-dev-main"].role == "roles/run.developer"
    error_message = "Each release points the job at its image."
  }

  assert {
    condition     = google_service_account_iam_member.deployer_acts_as_runtime["ge-dev-main"].role == "roles/iam.serviceAccountUser"
    error_message = "Setting the image deploys the job as the runtime account."
  }
}

run "the_first_image_is_pinned_and_the_job_can_leave_with_the_vm" {
  command = plan

  assert {
    condition     = strcontains(google_cloud_run_v2_job.billing["ge-dev-main"].template[0].template[0].containers[0].image, "@sha256:")
    error_message = "Until a release sets the image, the runtime account runs a pinned placeholder."
  }

  assert {
    condition     = !google_cloud_run_v2_job.billing["ge-dev-main"].deletion_protection
    error_message = "Turning the main VM off must be able to remove this job."
  }
}

run "cost_jump_alert_documentation_uses_configured_thresholds" {
  command = plan

  assert {
    condition = (
      !strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        "GE_WORKER_COST_JUMP_FLOOR_USD",
      )
      && !strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        "GE_WORKER_COST_JUMP_MULTIPLE",
      )
      && strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        "configured floor",
      )
      && strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        "multiple of its own prior seven-day average",
      )
      && strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        local.runbook,
      )
      && strcontains(
        google_monitoring_alert_policy.cost_line_jump["ge-dev-main"].documentation[0].content,
        "KMS line of 2026-11-16 was",
      )
    )
    error_message = "The alert documents its configured thresholds, runbook, and KMS example without environment-only names."
  }
}
