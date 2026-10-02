# A read-only identity for pulls from outside GCP: the worker mints a short-lived token
# as this account (keyless impersonation) and hands it to a VM over SSH.
variable "registry_puller_token_creators" {
  description = "Principals that may mint the puller's short-lived token."
  type        = set(string)
  default     = []
}

resource "google_project_service" "registry_identity" {
  for_each           = toset(["iamcredentials.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "registry_puller" {
  account_id   = "ge-registry-puller"
  display_name = "Read-only central registry puller"
}

resource "google_artifact_registry_repository_iam_member" "registry_puller" {
  location   = var.region
  repository = google_artifact_registry_repository.ge.repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.registry_puller.email}"
}

resource "google_service_account_iam_member" "registry_worker" {
  for_each           = var.registry_puller_token_creators
  service_account_id = google_service_account.registry_puller.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

moved {
  from = google_service_account.registry_puller[0]
  to   = google_service_account.registry_puller
}

moved {
  from = google_artifact_registry_repository_iam_member.aws_puller[0]
  to   = google_artifact_registry_repository_iam_member.registry_puller
}

output "registry_puller" {
  value = {
    repository      = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.ge.repository_id}"
    service_account = google_service_account.registry_puller.email
  }
}
