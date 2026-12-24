# The team operator image (ADR-0080) has a repository of its own, so its grants cover no
# other image. A project-wide role that reads images, such as editor, applies to it as well.

variable "operator_impersonator_member" {
  description = "IAM member of the operator, who pushes the team operator image; infra/control-plane/dev takes the same TF_VAR."
  type        = string
}

resource "google_artifact_registry_repository" "team_operator" {
  location      = var.region
  repository_id = "ge-team-operator"
  format        = "DOCKER"
  labels        = local.labels
  depends_on    = [google_project_service.apis]
}

# The trial VM pulls the image and the operator pushes it.
resource "google_artifact_registry_repository_iam_member" "team_operator_pull" {
  location   = var.region
  repository = google_artifact_registry_repository.team_operator.repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.runner.email}"
}

# A hosted team job runs as its canary's account (ADR-0036, rollout step 4), whose VM pulls it too.
resource "google_artifact_registry_repository_iam_member" "canary_team_operator_pull" {
  for_each   = google_service_account.canary_runner
  location   = var.region
  repository = google_artifact_registry_repository.team_operator.repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${each.value.email}"
}

resource "google_artifact_registry_repository_iam_member" "team_operator_push" {
  location   = var.region
  repository = google_artifact_registry_repository.team_operator.repository_id
  role       = "roles/artifactregistry.writer"
  member     = var.operator_impersonator_member
}
