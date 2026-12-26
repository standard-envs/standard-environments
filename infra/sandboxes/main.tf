# Where sandboxes run. A customer has root on a sandbox VM, so what holds it in is the
# network here and the fact that no VM carries a Google identity.

locals {
  labels     = { ge-managed = "true", ge-env = var.environment_name }
  api_member = "serviceAccount:${var.api_service_account}"
  # Keyed by project and service, so one project for both gives no duplicate.
  # monitoring is enabled for the launcher's monitoring.timeSeries.list reads (STA-1164).
  gateway_services = var.gateway_enabled ? ["certificatemanager", "dns", "iap"] : []
  apis = merge(
    { for service in concat(["compute", "iam", "iamcredentials", "logging", "monitoring", "pubsub"], local.gateway_services) :
    "${var.sandbox_project_id}/${service}" => { project = var.sandbox_project_id, service = "${service}.googleapis.com" } },
    { for service in ["artifactregistry", "cloudkms", "iamcredentials", "secretmanager", "storage"] :
    "${var.project_id}/${service}" => { project = var.project_id, service = "${service}.googleapis.com" } },
  )
}

resource "google_project_service" "apis" {
  for_each           = local.apis
  project            = each.value.project
  service            = each.value.service
  disable_on_destroy = false
}
