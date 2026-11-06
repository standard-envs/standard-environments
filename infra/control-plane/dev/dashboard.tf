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
      # Usage: SQL rows over Log Analytics, read from the lines the app writes.
      {
        title      = "Users online (distinct per 5 min)"
        sql        = "${local.usage_lines.api_request} SELECT timestamp, JSON_VALUE(line.user) AS user FROM lines WHERE JSON_VALUE(line.user) IS NOT NULL"
        dimensions = [{ column = "timestamp", columnType = "TIMESTAMP", timeBinSize = "300s" }]
        measures   = [{ column = "user", aggregationFunction = { type = "count-distinct" } }]
      },
      {
        title      = "Page views by area (hourly)"
        sql        = "${local.usage_lines.page_view} SELECT timestamp, ${local.page_area} AS area FROM lines"
        dimensions = [{ column = "timestamp", columnType = "TIMESTAMP", timeBinSize = "3600s" }]
        measures   = [{ aggregationFunction = { type = "count" } }]
        breakdowns = [{ column = "area", limit = 10, aggregationFunction = { type = "count" }, sortOrder = "SORT_ORDER_DESCENDING" }]
        plot       = "STACKED_BAR"
      },
      {
        title      = "People by area"
        sql        = "${local.usage_lines.page_view} SELECT ${local.page_area} AS area, JSON_VALUE(line.user) AS user FROM lines"
        dimensions = [{ column = "area", columnType = "STRING", maxBinCount = 20, sortColumn = "user", sortOrder = "SORT_ORDER_DESCENDING" }]
        measures   = [{ column = "user", aggregationFunction = { type = "count-distinct" } }]
        plot       = "STACKED_BAR"
      },
      {
        title      = "Busiest API routes (requests per hour)"
        sql        = "${local.usage_lines.api_request} SELECT timestamp, JSON_VALUE(line.route) AS route FROM lines WHERE ${local.not_health}"
        dimensions = [{ column = "timestamp", columnType = "TIMESTAMP", timeBinSize = "3600s" }]
        measures   = [{ aggregationFunction = { type = "count" } }]
        breakdowns = [{ column = "route", limit = 10, aggregationFunction = { type = "count" }, sortOrder = "SORT_ORDER_DESCENDING" }]
        plot       = "STACKED_BAR"
      },
      {
        title      = "Slowest API routes (p95 ms to headers)"
        sql        = "${local.usage_lines.api_request} SELECT JSON_VALUE(line.route) AS route, CAST(JSON_VALUE(line.headers_ms) AS FLOAT64) AS headers_ms FROM lines WHERE ${local.not_health}"
        dimensions = [{ column = "route", columnType = "STRING", maxBinCount = 10, sortColumn = "headers_ms", sortOrder = "SORT_ORDER_DESCENDING" }]
        measures   = [{ column = "headers_ms", aggregationFunction = { type = "percentile", parameters = [{ intValue = "95" }] } }]
        plot       = "STACKED_BAR"
      },
      {
        title      = "API 5xx by route"
        sql        = "${local.usage_lines.api_request} SELECT timestamp, JSON_VALUE(line.route) AS route FROM lines WHERE CAST(JSON_VALUE(line.status) AS INT64) >= 500 AND ${local.not_health}"
        dimensions = [{ column = "timestamp", columnType = "TIMESTAMP", timeBinSize = "3600s" }]
        measures   = [{ aggregationFunction = { type = "count" } }]
        breakdowns = [{ column = "route", limit = 10, aggregationFunction = { type = "count" }, sortOrder = "SORT_ORDER_DESCENDING" }]
        plot       = "STACKED_BAR"
      },
    ]
  }
  # The `_Default` bucket's Log Analytics view, and the JSON after each usage line's tag:
  # `api_request` from ge_api/performance.py, `page_view` from the web's api/usage route.
  log_view = "`${var.project_id}.global._Default._AllLogs`"
  usage_lines = {
    for tag in ["api_request", "page_view"] : tag => join(" ", [
      "WITH lines AS (SELECT timestamp, SAFE.PARSE_JSON(REGEXP_EXTRACT(JSON_VALUE(json_payload.message), r'${tag} (\\{.*\\})$')) AS line",
      "FROM ${local.log_view} WHERE log_name = '${local.docker_log_name}'",
      "AND JSON_VALUE(json_payload.message) LIKE '%${tag} {%')",
    ])
  }
  # A page's area is its first path segment; uptime probes stay out of the route charts.
  page_area        = "REGEXP_EXTRACT(JSON_VALUE(line.path), r'^/([^/]*)')"
  not_health       = "JSON_VALUE(line.route) NOT LIKE '/health%'"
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
              # A `sql` row reads Log Analytics; any other row reads a metric filter.
              dataSets = [merge(
                { plotType = try(chart.plot, "LINE"), targetAxis = "Y1" },
                try(
                  {
                    timeSeriesQuery = { opsAnalyticsQuery = { sql = chart.sql } }
                    dimensions      = chart.dimensions
                    measures        = chart.measures
                  },
                  {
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
                  },
                ),
                try({ breakdowns = chart.breakdowns }, {}),
              )]
            }
          }
        },
      )]
    }
  })
  depends_on = [google_project_service.required, google_logging_project_bucket_config.default]
}

# The project's default log bucket with Log Analytics on, so the usage charts' SQL runs.
# The upgrade cannot be undone; its queries and the upgrade itself cost nothing.
resource "google_logging_project_bucket_config" "default" {
  project          = var.project_id
  location         = "global"
  bucket_id        = "_Default"
  retention_days   = 30
  enable_analytics = true
}
