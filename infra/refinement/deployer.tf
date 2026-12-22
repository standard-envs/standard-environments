# The private repository's Deploy workflow, on main, acts as the deployer with no stored key.
# Its own pool, because the grant below is to the whole pool.
resource "google_iam_workload_identity_pool" "deploy" {
  workload_identity_pool_id = "${local.name}-deploy"
  display_name              = "GE refinement deploy"
}

resource "google_iam_workload_identity_pool_provider" "deploy" {
  workload_identity_pool_id          = google_iam_workload_identity_pool.deploy.workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  attribute_mapping                  = { "google.subject" = "assertion.sub" }
  attribute_condition = join(" && ", [
    "assertion.repository == '${var.refinement_repository}'",
    "assertion.repository_id == '${var.refinement_repository_id}'",
    "assertion.repository_owner_id == '${var.github_repository_owner_id}'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.workflow_ref == '${var.refinement_repository}/.github/workflows/deploy.yml@refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

# Not attribute.repository_id: apply prints a grant's id, member included, and Deploy's log is public.
# The provider's condition already admits one repository.
resource "google_service_account_iam_member" "github_deploys" {
  service_account_id = google_service_account.this["deployer"].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.deploy.name}/*"
}

resource "google_cloud_run_v2_service_iam_member" "deployer_releases" {
  name     = google_cloud_run_v2_service.refinement.name
  location = var.region
  role     = "roles/run.developer"
  member   = local.members["deployer"]
}

# On this one job. Its run and delete rights add no reach: whoever sets the service's image already
# runs any code as the service's account.
resource "google_cloud_run_v2_job_iam_member" "deployer_runs_updates" {
  name     = google_cloud_run_v2_job.updates.name
  location = var.region
  role     = "roles/run.developer"
  member   = local.members["deployer"]
}

# A release copies one of the app's images into this root's repository, the only one a job may read.
# A member, not a binding: other roots grant on the app's repository too.
resource "google_artifact_registry_repository_iam_member" "deployer_reads_app_images" {
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = local.members["deployer"]
}

resource "google_service_account_iam_member" "deployer_acts_as_service" {
  service_account_id = google_service_account.this["service"].name
  role               = "roles/iam.serviceAccountUser"
  member             = local.members["deployer"]
}
