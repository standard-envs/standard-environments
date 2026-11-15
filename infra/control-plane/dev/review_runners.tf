# A review runner is one Batch VM per queued review job (`ge_api.services.review_runners`),
# and it runs code the pull request's author wrote. This account is that VM's alone: it
# holds no secret, bucket or database role, and the container never reaches its token.

locals {
  review_runner_member = "serviceAccount:${google_service_account.review_runner.email}"
}

resource "google_service_account" "review_runner" {
  account_id   = "ge-review-runner"
  display_name = "GE review runner VM"
}

# What Batch asks of any VM's account: report to Batch and write its logs.
resource "google_project_iam_member" "review_runner_vm" {
  for_each = toset(["roles/batch.agentReporter", "roles/logging.logWriter"])
  project  = var.project_id
  role     = each.value
  member   = local.review_runner_member
}

# The VM pulls the runner image, so it reads the one repository that holds it.
resource "google_artifact_registry_repository_iam_member" "review_runner_reads_images" {
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = local.review_runner_member
}

# Batch needs the submitting worker to act as the VM's account.
resource "google_service_account_iam_member" "worker_uses_review_runner" {
  service_account_id = google_service_account.review_runner.name
  role               = "roles/iam.serviceAccountUser"
  member             = local.batch_worker
}
