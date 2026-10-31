# The control plane's one page in Cloud Monitoring, beside the alerts that read the same numbers.

resource "google_logging_metric" "workflow_stalls" {
  for_each = local.main_vm
  name     = "ge/workflow_stalls"
  # Temporal's own lines: a slow workflow task, and the deadlock detector that fails one.
  filter = "${local.control_plane_logs} AND jsonPayload.message=~\"Workflow task exceeded|workflow didn.t yield\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    labels {
      key = "kind"
    }
  }
  label_extractors = {
    kind = "REGEXP_EXTRACT(jsonPayload.message, \"(Workflow task exceeded|didn.t yield)\")"
  }
}

resource "google_logging_metric" "process_cpu" {
  for_each = local.main_vm
  name     = "ge/process_cpu"
  # The line ge_core.process_logging.start_cpu_line writes each minute; 100 is one full core.
  filter          = "${local.control_plane_logs} AND jsonPayload.message=~\"process_cpu percent=\""
  value_extractor = "REGEXP_EXTRACT(jsonPayload.message, \"process_cpu percent=([0-9.]+)\")"
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    labels {
      key = "service"
    }
  }
  label_extractors = {
    service = local.service_label
  }
  bucket_options {
    linear_buckets {
      num_finite_buckets = 80
      width              = 10
      offset             = 0
    }
  }
}

locals {
  # One row per chart, so the next chart is a row. `by` groups the lines on a chart.
  dashboard_charts = {
    for name in local.main_vm : name => [
      {
        title   = "Main VM CPU"
        filter  = "resource.type = \"gce_instance\" AND metric.type = \"compute.googleapis.com/instance/cpu/utilization\" AND metric.label.instance_name = \"${name}\""
        aligner = "ALIGN_MEAN"
      },
      {
        title   = "CPU by process (100 = one core)"
        filter  = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.process_cpu[name].name}\""
        aligner = "ALIGN_PERCENTILE_95"
        reducer = "REDUCE_MAX"
        by      = ["metric.label.service"]
      },
      {
        title   = "Workflow stalls"
        filter  = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.workflow_stalls[name].name}\""
        aligner = "ALIGN_SUM"
        reducer = "REDUCE_SUM"
        by      = ["metric.label.kind"]
      },
      {
        title   = "Main VM memory used"
        filter  = "resource.type = \"gce_instance\" AND metric.type = \"compute.googleapis.com/instance/memory/balloon/ram_used\" AND metric.label.instance_name = \"${name}\""
        aligner = "ALIGN_MEAN"
      },
      {
        title   = "Job failures by reason"
        filter  = "resource.type = \"gce_instance\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.job_failures[name].name}\""
        aligner = "ALIGN_SUM"
        reducer = "REDUCE_SUM"
        by      = ["metric.label.reason"]
      },
      {
        title   = "Uptime checks passing"
        filter  = "resource.type = \"uptime_url\" AND metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\""
        aligner = "ALIGN_FRACTION_TRUE"
        reducer = "REDUCE_MEAN"
        by      = ["metric.label.check_id"]
      },
      {
        title   = "Cloud SQL CPU"
        filter  = "${local.cloud_sql_series} AND metric.type = \"cloudsql.googleapis.com/database/cpu/utilization\""
        aligner = "ALIGN_MEAN"
      },
      {
        title   = "Cloud SQL memory"
        filter  = "${local.cloud_sql_series} AND metric.type = \"cloudsql.googleapis.com/database/memory/utilization\""
        aligner = "ALIGN_MEAN"
      },
      {
        title   = "Cloud SQL connections"
        filter  = "${local.cloud_sql_series} AND metric.type = \"cloudsql.googleapis.com/database/postgresql/num_backends\""
        aligner = "ALIGN_MEAN"
        reducer = "REDUCE_SUM"
      },
    ]
  }
  cloud_sql_series = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${module.ge_database.instance_name}\""
}

resource "google_monitoring_dashboard" "control_plane" {
  for_each = local.main_vm
  dashboard_json = jsonencode({
    displayName = "GE control plane"
    mosaicLayout = {
      columns = 48
      # Monitoring drops a zero position and any unset field and adds the axis, so this
      # sends exactly what it keeps: anything else shows a diff on every plan.
      tiles = [for index, chart in local.dashboard_charts[each.key] : merge(
        index % 3 == 0 ? {} : { xPos = (index % 3) * 16 },
        index < 3 ? {} : { yPos = floor(index / 3) * 16 },
        {
          width  = 16
          height = 16
          widget = {
            title = chart.title
            xyChart = {
              dataSets = [{
                plotType   = "LINE"
                targetAxis = "Y1"
                timeSeriesQuery = {
                  timeSeriesFilter = {
                    filter = chart.filter
                    aggregation = merge(
                      { alignmentPeriod = "60s", perSeriesAligner = chart.aligner },
                      try({ crossSeriesReducer = chart.reducer }, {}),
                      try({ groupByFields = chart.by }, {}),
                    )
                  }
                }
              }]
            }
          }
        },
      )]
    }
  })
  depends_on = [google_project_service.required]
}
