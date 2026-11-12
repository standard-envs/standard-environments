# Plugin triggers (`[trigger]` in a plugin.toml): a plugin's source publishes to a topic this
# project already holds, and each deployment's worker pulls its own subscription of it, as
# `<subscription>-<deployment>` (`ge_core.plugin_trigger.subscription_path`). The subscription
# stays pull: nothing here pushes to the app. Terraform is applied after the merge, never from a lane.

variable "plugin_triggers" {
  description = "Triggered plugins by manifest subscription name: the existing topic each reads, the secrets its intake reads, and the ones a sign-in replaces."
  type = map(object({
    topic   = string
    secrets = list(string)
    writes  = optional(list(string), [])
  }))
  default = {
    # Gmail's watch topic and the Desktop client and refresh token alert triage's intake trades
    # for mailbox access, and the App key it mints a read token from to see a recorded pull
    # request's state; deep-alert-triage's Terraform owns the topic and the secrets.
    "alert-triage-gmail" = {
      topic = "alert-triage-gmail"
      secrets = [
        "alert-triage-gmail-oauth-client",
        "alert-triage-gmail-refresh-token",
        "alert-triage-github-app",
        # The renewal tells Slack when it fails; the sign-in link reads the Web client.
        "alert-triage-slack-bot-token",
        "alert-triage-gmail-web-client",
        # The card's "Sign in to GitHub" reads its OAuth App.
        "alert-triage-github-oauth-client",
      ]
      # A "Sign in again" stores a new refresh token beside the client that issued it;
      # "Sign in to GitHub" stores the OAuth token the executor and fixer push with.
      writes = [
        "alert-triage-gmail-oauth-client",
        "alert-triage-gmail-refresh-token",
        "alert-triage-github-oauth-token",
      ]
    }
  }
}

locals {
  plugin_trigger_subscriptions = {
    for pair in setproduct(keys(var.plugin_triggers), var.event_deployments) :
    "${pair[0]}-${pair[1]}" => { base = pair[0], deployment = pair[1] }
  }
  plugin_trigger_secrets = toset(flatten([for trigger in var.plugin_triggers : trigger.secrets]))
  plugin_trigger_writes  = toset(flatten([for trigger in var.plugin_triggers : trigger.writes]))
}

resource "google_pubsub_subscription" "plugin_trigger" {
  for_each = local.plugin_trigger_subscriptions
  name     = each.key
  topic    = "projects/${var.project_id}/topics/${var.plugin_triggers[each.value.base].topic}"
  # The consumer reads the source, launches and commits before it acks; the intake's calls
  # can take a while, so 120 s keeps a slow batch from being redelivered under itself.
  ack_deadline_seconds       = 120
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
  depends_on = [google_project_service.required]
}

# The worker process builds every Google client as this account (gcp_batch/credentials.py).
resource "google_pubsub_subscription_iam_member" "worker_consumes_plugin_triggers" {
  for_each     = google_pubsub_subscription.plugin_trigger
  subscription = each.value.name
  role         = "roles/pubsub.subscriber"
  member       = local.batch_worker
}

# The intake reads its source's credentials from Secret Manager as that account.
resource "google_secret_manager_secret_iam_member" "worker_reads_plugin_trigger_secrets" {
  for_each  = local.plugin_trigger_secrets
  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = local.batch_worker
}

# A sign-in (the API, as the same account) adds versions to these and reads nothing more.
resource "google_secret_manager_secret_iam_member" "worker_writes_plugin_sign_in_secrets" {
  for_each  = local.plugin_trigger_writes
  project   = var.project_id
  secret_id = each.value
  role      = "roles/secretmanager.secretVersionAdder"
  member    = local.batch_worker
}

# Each deployment's pull subscription for each triggered plugin.
output "plugin_trigger_subscriptions" {
  value = { for name, sub in google_pubsub_subscription.plugin_trigger : name => sub.id }
}
