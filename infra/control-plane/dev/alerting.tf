# Production alerting for the main VM: log-based alerts on the control-plane containers'
# CRITICAL, ERROR and job-failure lines, and uptime checks through the Cloudflare tunnel.

locals {
  alert_channels = [for channel in google_monitoring_notification_channel.alerts : channel.id]
  # gcplogs writes each container line to jsonPayload.message, with no severity set;
  # the alerts and the usage charts in dashboard.tf read this one log.
  docker_log_name = "projects/${var.project_id}/logs/gcplogs-docker-driver"
  control_plane_logs = join(" AND ", [
    "logName=\"${local.docker_log_name}\"",
    "jsonPayload.container.metadata.\"com.docker.compose.service\"=(\"api\" OR \"worker\" OR \"score-worker\" OR \"finish-worker\")",
  ])
  # ge_core.process_logging puts the level third; uvicorn's own lines start with it.
  # Character classes, not backslashes: no escaping to get wrong between HCL and the filter.
  level_match = {
    for level in ["WARNING", "ERROR", "CRITICAL"] :
    level => "jsonPayload.message=~\"^[^ ]+ [^ ]+ ${level} |^${level}:\""
  }
  service_label = "EXTRACT(jsonPayload.container.metadata.\"com.docker.compose.service\")"
  logger_label  = "REGEXP_EXTRACT(jsonPayload.message, \"[[]([^]]+)[]]\")"
  # A failed job the user's own configuration caused does not page the operator.
  user_caused_failure_reasons = [
    "credential_configuration",
    "credential_unusable",
    "owner_inactive",
    "environment_configuration",
    "task_secret_missing",
  ]
  uptime_paths = {
    site = { path = "/health", name = "site down" }
    api  = { path = "/health/api", name = "API not ready" }
  }
  runbook = "Runbook: okf/runbooks/main-vm.md, section Alerts."
}

resource "google_logging_metric" "error_lines" {
  for_each = local.main_vm
  name     = "ge/error_lines"
  filter   = "${local.control_plane_logs} AND ${local.level_match.ERROR}"
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "service"
    }
    labels {
      key = "logger"
    }
  }
  label_extractors = {
    service = local.service_label
    logger  = local.logger_label
  }
}

resource "google_logging_metric" "warning_lines" {
  for_each = local.main_vm
  name     = "ge/warning_lines"
  filter   = "${local.control_plane_logs} AND ${local.level_match.WARNING}"
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "service"
    }
    labels {
      key = "logger"
    }
  }
  label_extractors = {
    service = local.service_label
    logger  = local.logger_label
  }
}

resource "google_logging_metric" "undrained_passes" {
  for_each = local.main_vm
  name     = "ge/undrained_passes"
  # The line `refresh_stale` (trace_metrics.py) logs for a start pass that could not list its
  # trials or left some unsaved; a trial's own `refresh failed trial=` line is not counted.
  # Review asked for a marker in place of the wording: test_repeated_work_alerts.py runs this
  # regex on the lines `refresh_stale` really logs, so a reworded line fails that test.
  filter = "${local.control_plane_logs} AND jsonPayload.message=~\" refresh ([{].*'(unavailable|failed)': |unavailable type=)\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "pass"
    }
  }
  label_extractors = {
    pass = "REGEXP_EXTRACT(jsonPayload.message, \"[]] (.+) refresh \")"
  }
}

resource "google_logging_metric" "job_failures" {
  for_each = local.main_vm
  name     = "ge/job_failures"
  # The line ge_api.db.session logs once per job a committed transaction failed.
  filter = "${local.control_plane_logs} AND jsonPayload.message=~\" WARNING [[]ge_api[.]db[.]session[]] job failed \""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "kind"
    }
    labels {
      key = "reason"
    }
  }
  label_extractors = {
    kind   = "REGEXP_EXTRACT(jsonPayload.message, \" kind=([^ ]+)\")"
    reason = "REGEXP_EXTRACT(jsonPayload.message, \" reason=([^ ]+)\")"
  }
}

resource "google_logging_metric" "missed_events" {
  for_each = local.main_vm
  name     = "ge/missed_events"
  # The reconcile's lines for a state change no Pub/Sub event delivered (KTD5, KTD8).
  filter = "${local.control_plane_logs} AND jsonPayload.message:(\"batch event missed\" OR \"cloud run event missed\")"
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "source"
    }
  }
  label_extractors = {
    source = "REGEXP_EXTRACT(jsonPayload.message, \"(batch|cloud run) event missed\")"
  }
}

resource "google_logging_metric" "org_spend_threshold" {
  for_each = local.main_vm
  name     = "ge/org_spend_threshold"
  # Any logger: the module that rebuilds the totals depends on the build.
  filter = "${local.control_plane_logs} AND ${local.level_match.WARNING} AND jsonPayload.message:\"] org spend threshold crossed month=\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "month"
    }
    labels {
      key = "organization"
    }
    labels {
      key = "threshold"
    }
  }
  label_extractors = {
    month        = "REGEXP_EXTRACT(jsonPayload.message, \" month=([0-9]{4}-[0-9]{2})\")"
    organization = "REGEXP_EXTRACT(jsonPayload.message, \" organization=([^ ]+)\")"
    threshold    = "REGEXP_EXTRACT(jsonPayload.message, \" threshold=([0-9]+)$\")"
  }
}

resource "google_monitoring_alert_policy" "org_spend_threshold" {
  for_each              = local.main_vm
  display_name          = "GE organization spend threshold crossed"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "One committed threshold crossing per organization, month and threshold"
    condition_threshold {
      filter          = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.org_spend_threshold[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    notification_prompts = ["OPENED"]
    auto_close           = "1800s"
  }
  documentation {
    content   = "Organization $${metric.label.organization} exceeded $${metric.label.threshold} cents in $${metric.label.month}. Find the `org spend threshold crossed` warning for the actual amount. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "critical_lines" {
  for_each              = local.main_vm
  display_name          = "GE critical log line"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "CRITICAL from api, worker, score-worker or finish-worker"
    condition_matched_log {
      filter           = "${local.control_plane_logs} AND ${local.level_match.CRITICAL}"
      label_extractors = { service = local.service_label }
    }
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }
  documentation {
    content   = "A control-plane process logged CRITICAL: a worker that refused to poll, crashed or stalled. A stall is followed by every thread's stack in the same container's log. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "error_lines" {
  for_each              = local.main_vm
  display_name          = "GE error log lines"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "ERROR lines by service and logger"
    condition_threshold {
      filter          = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.error_lines[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "One or more ERROR lines from the named service and logger in the last 5 minutes. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "job_failures" {
  for_each              = local.main_vm
  display_name          = "GE failed jobs"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "Failed jobs by kind and reason"
    condition_threshold {
      filter = join(" AND ", concat(
        ["resource.type = \"gce_instance\"", "metric.type = \"logging.googleapis.com/user/${google_logging_metric.job_failures[each.key].name}\""],
        [for reason in local.user_caused_failure_reasons : "metric.label.reason != \"${reason}\""],
      ))
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "Jobs reached failed with the named kind and reason. The `job failed` log lines carry each job id, lane and retryable flag. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "missed_events" {
  for_each              = local.main_vm
  display_name          = "GE missed job events"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "Batch or Cloud Run events missed, by source"
    condition_threshold {
      filter          = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.missed_events[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "The reconcile found a job or run whose state changed with no Pub/Sub event: a publisher grant is wrong or missing, the sink is broken, or the consumer is down. Check the subscriptions' oldest unacked age. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# From 2026-11-15 to 2026-11-20 every worker start logged `trial records refresh {'unavailable':
# 4950}` and read the vault for each; one outage leaves one such line, a loop leaves two in a day.
# Review asked to leave out `trace metrics`, which has left one trial unsaved at every start since
# 2026-11-10: that is the repeat this policy reports, so it opens for that pass when applied.
resource "google_monitoring_alert_policy" "undrained_passes" {
  for_each              = local.main_vm
  display_name          = "GE start pass left work undone"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "A worker start pass left trials unsaved twice in a day, by pass"
    condition_threshold {
      filter          = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.undrained_passes[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "0s"
      aggregations {
        alignment_period   = "86400s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    # A day, as the window: the docs count auto-close from when data stops arriving, and passes
    # come hours apart, so 30 minutes could close the incident and open one at each worker start.
    auto_close = "86400s"
  }
  documentation {
    content   = "The named worker start pass (`trial records` or `trace metrics`) could not list its trials, or left some unsaved, on two or more passes in 24 hours, so each worker start repeats the same work. Its line, `<pass> refresh {...}`, counts those trials under `unavailable` and `failed`. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# Busiest hour of WARNING lines per logger, 2026-11-13 to 20: ge_api.services.job_logs 4,993 (11-20)
# and ge_api.db.background 2,074 (11-16), both loops; every other logger stayed at or under 168.
# Review asked for a higher threshold in case a backfill warns 1,200 times in an hour: no logger
# outside the two loops passed 168 in that week, so 1,000 stands until a measured burst passes it.
resource "google_monitoring_alert_policy" "warning_flood" {
  for_each              = local.main_vm
  display_name          = "GE warning flood"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "More than 1,000 WARNING lines in an hour, by service and logger"
    condition_threshold {
      filter          = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.warning_lines[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1000
      duration        = "0s"
      aggregations {
        alignment_period   = "3600s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "The named service and logger wrote more than 1,000 WARNING lines in an hour: work that repeats, such as a retry loop or a pass that never finishes. Read the lines with `jsonPayload.message=~\"^[^ ]+ [^ ]+ WARNING \"` on that service. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# The one line a `ge-billing` pass logs when bill lines jumped in it.
# One line a pass: a matched-log policy notifies at most once in its rate-limit period.
resource "google_monitoring_alert_policy" "cost_line_jump" {
  for_each              = local.main_vm
  display_name          = "GE bill line jumped"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "A billing pass found bill lines far above their own average"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_job\"",
        "resource.labels.job_name=\"${google_cloud_run_v2_job.billing[each.key].name}\"",
        "textPayload:\"cost lines jumped n=\"",
      ])
    }
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }
  documentation {
    content   = "A service and SKU on the bill reached the configured floor and multiple of its own prior seven-day average. The log line lists each one with its day, cost and average. Find the change that made the line appear: a jump can be the first sign of work that repeats, as the KMS line of 2026-11-16 was. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# On 2026-11-14 three passes failed (two timed out, one exited 1) and nothing paged. Cloud Run
# records a timed-out execution as result "failed", though its task exits 0.
resource "google_monitoring_alert_policy" "billing_failures" {
  for_each              = local.main_vm
  display_name          = "GE billing pass failed"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "A ge-billing execution failed or timed out"
    # Review note: the metric counts ended executions, so a timeout pages at six hours;
    # cloud_sql_cpu and cloud_sql_lock_waits are the early pages for a stuck statement.
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "resource.labels.job_name = \"${google_cloud_run_v2_job.billing[each.key].name}\"",
        "metric.type = \"run.googleapis.com/job/completed_execution_count\"",
        "metric.label.result = \"failed\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "A `ge-billing` execution ended failed: its container exited non-zero or it reached the six-hour timeout, and its execution's message in Cloud Run says which. Nothing is lost, since the next pass starts from the import's watermark, but a timeout means the pass waited six hours, on a Postgres statement, the import's advisory lock or the BigQuery export query; the runbook says how to tell which. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# Cloud Run counts a timed-out execution as result "failed", covering non-zero exits and 2 h timeouts.
resource "google_monitoring_alert_policy" "sandbox_bake_failures" {
  for_each              = local.sandbox_bake_job
  display_name          = "GE sandbox base bake failed"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "A ge-sandbox-base-bake execution failed or timed out"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"cloud_run_job\"",
        "resource.labels.job_name = \"${google_cloud_run_v2_job.sandbox_bake[each.key].name}\"",
        "metric.type = \"run.googleapis.com/job/completed_execution_count\"",
        "metric.label.result = \"failed\"",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "A `ge-sandbox-base-bake` execution ended failed or hit its two-hour timeout. Inspect the execution logs and `sandbox-base/state.json` in the release bucket; the current `sandbox-base` image family stays in place until a later bake promotes. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# Catches failed job updates (v2 UpdateJob PATCH with startExecutionToken or v1 ReplaceJob)
# that never create an execution; Jobs.RunJob is DATA_WRITE and not logged in activity.
resource "google_monitoring_alert_policy" "sandbox_bake_update_failures" {
  for_each              = local.sandbox_bake_job
  display_name          = "GE sandbox base bake job update failed"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "A ge-sandbox-base-bake update failed without an execution"
    condition_matched_log {
      filter = join(" AND ", [
        "resource.type=\"cloud_run_job\"",
        "resource.labels.job_name=\"${google_cloud_run_v2_job.sandbox_bake[each.key].name}\"",
        "logName=(\"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Factivity\" OR \"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Fsystem_event\")",
        "protoPayload.methodName=~\"Jobs[.](UpdateJob|ReplaceJob)$\"",
        "(protoPayload.status.code>0 OR severity>=ERROR)",
      ])
    }
  }
  alert_strategy {
    # Review finding invalid (PR 5128, Code rule 12): Cloud Monitoring requires
    # notification_rate_limit on condition_matched_log policies (300 s minimum).
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }
  documentation {
    content   = "An update call on `ge-sandbox-base-bake` failed before an execution could run. Check the Cloud Audit log entry for `protoPayload.status` and the Deploy `sandbox-base` job summary. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# ERROR and above from the Cloud Run gateway and jobs, which no other policy reads; the 300s rate
# limit records the 2026-11-14 burst of 1,134 gateway error events in one day.
resource "google_monitoring_alert_policy" "cloud_run_errors" {
  for_each              = local.main_vm
  display_name          = "GE Cloud Run error log line"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "ERROR and above from a Cloud Run service or job"
    condition_matched_log {
      filter = join(" OR ", [
        "(resource.type=\"cloud_run_revision\" AND severity>=ERROR)",
        "(resource.type=\"cloud_run_job\" AND severity>=ERROR)",
      ])
    }
  }
  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "1800s"
  }
  documentation {
    content   = "A Cloud Run service or job logged ERROR or above: a gateway request failed or a job pass errored. ${local.runbook}"
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_uptime_check_config" "public" {
  for_each     = var.main_vm_enabled ? local.uptime_paths : {}
  display_name = "GE ${each.value.name}: https://${var.public_web_host}${each.value.path}"
  timeout      = "10s"
  period       = "60s"
  http_check {
    path         = each.value.path
    port         = 443
    use_ssl      = true
    validate_ssl = true
    accepted_response_status_codes {
      status_class = "STATUS_CLASS_2XX"
    }
  }
  monitored_resource {
    type = "uptime_url"
    labels = {
      project_id = var.project_id
      host       = var.public_web_host
    }
  }
  # A host or path change replaces the check, and Monitoring refuses to delete one an alert policy still names;
  # creating the new check first lets the policy move to it before the old one goes.
  lifecycle {
    create_before_destroy = true
  }
  depends_on = [google_project_service.required]
}

resource "google_monitoring_alert_policy" "uptime" {
  for_each              = google_monitoring_uptime_check_config.public
  display_name          = "GE ${local.uptime_paths[each.key].name}"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "${local.uptime_paths[each.key].path} failing in two or more regions"
    condition_threshold {
      filter          = "resource.type = \"uptime_url\" AND metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\" AND metric.label.check_id = \"${each.value.uptime_check_id}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 1
      duration        = "120s"
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_NEXT_OLDER"
        cross_series_reducer = "REDUCE_COUNT_FALSE"
        group_by_fields      = ["resource.label.host"]
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = "https://${var.public_web_host}${local.uptime_paths[each.key].path} failed from two or more regions for two minutes. If /health fails too, the tunnel or web is down; if only /health/api fails, the API, its database or storage, or Temporal is down or hung (it answers 503 after 8 s); the web log names which. ${local.runbook}"
    mime_type = "text/markdown"
  }
}
