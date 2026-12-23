# The gateway's image has a repository of its own: Google grants reading per repository,
# so the grant below covers none of our other images.

resource "google_artifact_registry_repository" "gateway" {
  project       = var.project_id
  location      = var.region
  repository_id = "sandbox-gateway"
  format        = "DOCKER"
  labels        = local.labels
  depends_on    = [google_project_service.apis]
}

resource "google_artifact_registry_repository_iam_member" "gateway_pull" {
  project    = var.project_id
  location   = var.region
  repository = google_artifact_registry_repository.gateway.repository_id
  role       = "roles/artifactregistry.reader"
  member     = local.gateway_member
}
