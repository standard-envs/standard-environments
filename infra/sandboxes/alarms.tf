# Emails a person when one sandbox VM has sent out too much. Google measures it outside the VM
# (ADR-0090), and the alarm stops nothing itself.

locals {
  # Deploy passes an unset secret as "". A pasted one may end in a line break, which tonumber refuses.
  egress_alarm_bytes = trimspace(var.sandbox_egress_alarm_bytes)
  # No level makes neither the channel nor the policy.
  egress_alarms = nonsensitive(local.egress_alarm_bytes != "") ? 1 : 0
}

resource "google_monitoring_notification_channel" "sandbox_alerts" {
  count        = local.egress_alarms
  display_name = "Sandbox alerts"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
  depends_on = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "sandbox_egress" {
  count                 = local.egress_alarms
  display_name          = "Sandbox VM sending out a lot of data"
  combiner              = "OR"
  notification_channels = [google_monitoring_notification_channel.sandbox_alerts[count.index].id]
  conditions {
    display_name = "Bytes one sandbox VM sent in 24 hours"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"compute.googleapis.com/instance/network/sent_bytes_count\"",
        "metric.label.instance_name = starts_with(\"se-sbx-\")",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = tonumber(local.egress_alarm_bytes)
      duration        = "0s"
      # A day's window catches a slow sender too, and a fast one as soon as it crosses.
      # Review finding, invalid: Google allows a threshold alignment period of up to 25 hours
      # (cloud.google.com/monitoring/alerts/concepts-indepth), and `duration` is 0.
      aggregations {
        alignment_period     = "86400s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = ["metric.label.instance_name", "resource.label.zone"]
      }
    }
  }
  alert_strategy {
    auto_close = "86400s"
  }
  documentation {
    subject   = "Sandbox VM $${metric.label.instance_name} is sending out a lot of data"
    content   = <<-EOT
      `$${metric.label.instance_name}`: the hex after `se-sbx-` is the sandbox id (`se-sbx-build-`: an image build). More: infra/sandboxes/README.md.

      Suspend it, which keeps its disks: `gcloud compute instances suspend $${metric.label.instance_name} --zone=$${resource.label.zone} --project=${var.sandbox_project_id}`. Only if that fails, `stop` it: that ends the sandbox and erases them.
    EOT
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.apis]
}
