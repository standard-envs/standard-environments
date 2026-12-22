# Where sandboxes run. A customer has root on a sandbox VM, so what holds it in is the
# network here and the fact that no VM carries a Google identity.

locals {
  labels     = { ge-managed = "true", ge-env = var.environment_name }
  api_member = "serviceAccount:${var.api_service_account}"
  # Keyed by project and service, so one project for both gives no duplicate.
  # Review (pre-push), shown invalid: Monitoring needs no row, because Google switches it on in
  # a project made with gcloud or the console.
  apis = merge(
    { for service in ["compute", "iam", "iamcredentials", "logging", "pubsub"] :
    "${var.sandbox_project_id}/${service}" => { project = var.sandbox_project_id, service = "${service}.googleapis.com" } },
    { for service in ["artifactregistry", "cloudkms", "iamcredentials", "storage"] :
    "${var.project_id}/${service}" => { project = var.project_id, service = "${service}.googleapis.com" } },
  )
}

resource "google_project_service" "apis" {
  for_each           = local.apis
  project            = each.value.project
  service            = each.value.service
  disable_on_destroy = false
}
