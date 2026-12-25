# Acts when one sandbox VM has sent out too much, as Google measures it outside the VM (ADR-0090).
# The alarm level emails a person, and the stop level publishes a message for the sandbox worker.

locals {
  # Deploy passes an unset secret as "". A pasted one may end in a line break, which tonumber refuses.
  egress_bytes = {
    alarm = trimspace(var.sandbox_egress_alarm_bytes)
    stop  = trimspace(var.sandbox_egress_stop_bytes)
  }
  # A level that is not set makes nothing. Only the names are keys, so no level shows in a plan.
  egress_levels = toset([for level, bytes in local.egress_bytes : level if nonsensitive(bytes != "")])

  # What differs between the two policies. A policy sends to all its channels, so each level has one.
  egress_policies = {
    alarm = {
      display_name = "Sandbox VM sending out a lot of data"
      channels     = google_monitoring_notification_channel.sandbox_alerts[*].id
      grouping     = ["metric.label.instance_name", "resource.label.zone"]
      user_labels  = null
      repeated_to  = []
    }
    # The worker is to know this message by its label and match the VM's id, which the grouping keeps.
    stop = {
      display_name = "Sandbox VM to stop for what it sends out"
      channels     = google_monitoring_notification_channel.sandbox_stop[*].id
      grouping     = ["resource.label.instance_id", "metric.label.instance_name", "resource.label.zone"]
      user_labels  = { ge-action = "stop" }
      repeated_to  = google_monitoring_notification_channel.sandbox_stop[*].id
    }
  }
}

resource "google_monitoring_notification_channel" "sandbox_alerts" {
  count        = contains(local.egress_levels, "alarm") ? 1 : 0
  display_name = "Sandbox alerts"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
  depends_on = [google_project_service.apis]
}

# The stop message goes on the VM events topic (events.tf): no second topic or subscription.
resource "google_monitoring_notification_channel" "sandbox_stop" {
  count        = contains(local.egress_levels, "stop") ? 1 : 0
  display_name = "Sandbox worker"
  type         = "pubsub"
  labels = {
    topic = google_pubsub_topic.sandbox_events.id
  }
  depends_on = [google_project_service.apis]
}

# For the number in the account below: needs resourcemanager.projects.get on the sandbox project,
# which its owner has, and Deploy applies as its owner (README).
data "google_project" "sandbox" {
  count      = contains(local.egress_levels, "stop") ? 1 : 0
  project_id = var.sandbox_project_id
}

# Google makes this account with the project's first Pub/Sub channel, so the grant waits for one.
resource "google_pubsub_topic_iam_member" "monitoring_publishes_sandbox_events" {
  count      = contains(local.egress_levels, "stop") ? 1 : 0
  topic      = google_pubsub_topic.sandbox_events.name
  role       = "roles/pubsub.publisher"
  member     = "serviceAccount:service-${data.google_project.sandbox[count.index].number}@gcp-sa-monitoring-notification.iam.gserviceaccount.com"
  depends_on = [google_monitoring_notification_channel.sandbox_stop]
}

# The alarm's address from before there was a second policy.
moved {
  from = google_monitoring_alert_policy.sandbox_egress[0]
  to   = google_monitoring_alert_policy.sandbox_egress["alarm"]
}

resource "google_monitoring_alert_policy" "sandbox_egress" {
  for_each              = local.egress_levels
  display_name          = local.egress_policies[each.key].display_name
  combiner              = "OR"
  notification_channels = local.egress_policies[each.key].channels
  user_labels           = local.egress_policies[each.key].user_labels
  conditions {
    display_name = "Bytes one sandbox VM sent in 24 hours"
    condition_threshold {
      filter = join(" AND ", [
        "resource.type = \"gce_instance\"",
        "metric.type = \"compute.googleapis.com/instance/network/sent_bytes_count\"",
        "metric.label.instance_name = starts_with(\"se-sbx-\")",
      ])
      comparison      = "COMPARISON_GT"
      threshold_value = tonumber(local.egress_bytes[each.key])
      duration        = "0s"
      # A day's window catches a slow sender too, and a fast one as soon as it crosses.
      # Review finding, invalid: Google allows a threshold alignment period of up to 25 hours
      # (cloud.google.com/monitoring/alerts/concepts-indepth), and `duration` is 0.
      aggregations {
        alignment_period     = "86400s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
        group_by_fields      = local.egress_policies[each.key].grouping
      }
    }
  }
  alert_strategy {
    auto_close = "86400s"
    # Google sends an open stop again, so a sandbox started meanwhile is named again.
    dynamic "notification_channel_strategy" {
      for_each = local.egress_policies[each.key].repeated_to
      content {
        notification_channel_names = [notification_channel_strategy.value]
        renotify_interval          = "1800s"
      }
    }
  }
  dynamic "documentation" {
    for_each = each.key == "alarm" ? [1] : []
    content {
      subject   = "Sandbox VM $${metric.label.instance_name} is sending out a lot of data"
      content   = <<-EOT
        `$${metric.label.instance_name}`: the hex after `se-sbx-` is the sandbox id (`se-sbx-build-`: an image build). More: infra/sandboxes/README.md.

        Suspend it, which keeps its disks: `gcloud compute instances suspend $${metric.label.instance_name} --zone=$${resource.label.zone} --project=${var.sandbox_project_id}`. Only if that fails, `stop` it: that ends the sandbox and erases them.
      EOT
      mime_type = "text/markdown"
    }
  }
  # Not on the grant: one that fails would hold back the alarm too, and an open stop is sent again.
  depends_on = [google_project_service.apis]
}
