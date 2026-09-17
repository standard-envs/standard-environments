# 426: GitHub Actions publishes the batch-runner image to this registry on
# every main merge that touches its inputs (.github/workflows/
# publish-runner-image.yml) -- keyless, scoped to that one workflow file on
# a push to main, never a PR or another branch.

resource "google_project_service" "workload_identity_apis" {
  for_each           = toset(["sts.googleapis.com", "iamcredentials.googleapis.com"])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_iam_workload_identity_pool" "github_runner_image_publish" {
  project                   = var.project_id
  workload_identity_pool_id = "ge-runner-image-publish"
  display_name              = "GE runner image publish"
  description               = "Keyless GitHub Actions identity for the runner-image CI publisher (426)."
}

resource "google_iam_workload_identity_pool_provider" "github_runner_image_publish" {
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_runner_image_publish.workload_identity_pool_id
  workload_identity_pool_provider_id = "github-actions"
  display_name                       = "Runner image publish"

  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository"    = "assertion.repository"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.workflow_ref"  = "assertion.workflow_ref"
    "attribute.ref"           = "assertion.ref"
  }
  # Scoped to one workflow file, on main, by push (a merge) or manual
  # dispatch -- never a PR, a fork, or any other workflow in the repository.
  attribute_condition = join(" && ", [
    "assertion.repository == '${var.github_repository}'",
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository_owner_id == '${var.github_repository_owner_id}'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.event_name in ['push', 'workflow_dispatch']",
    "assertion.workflow_ref == '${var.github_repository}/.github/workflows/publish-runner-image.yml@refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  depends_on = [google_project_service.workload_identity_apis]
}

resource "google_service_account" "runner_image_publisher" {
  project      = var.project_id
  account_id   = "ge-runner-image-publisher"
  display_name = "Runner image CI publisher (426)"
}

# Writer, not admin: publish a tag and its digest, never manage the repository.
resource "google_artifact_registry_repository_iam_member" "runner_image_publisher" {
  location   = var.region
  repository = google_artifact_registry_repository.ge.repository_id
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.runner_image_publisher.email}"
}

resource "google_service_account_iam_member" "github_runner_image_publisher" {
  service_account_id = google_service_account.runner_image_publisher.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github_runner_image_publish.name}/attribute.repository_id/${var.github_repository_id}"
}

output "runner_image_publish_workload_identity_provider" {
  value = google_iam_workload_identity_pool_provider.github_runner_image_publish.name
}

output "runner_image_publish_service_account" {
  value = google_service_account.runner_image_publisher.email
}

# The AWS registry federation enabled these two APIs conditionally before 426;
# the same keys move here so an apply never plans a destroy and re-create.
moved {
  from = google_project_service.registry_identity
  to   = google_project_service.workload_identity_apis
}
