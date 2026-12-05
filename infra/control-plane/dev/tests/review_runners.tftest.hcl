mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
  }
}

override_resource {
  target          = google_service_account.review_runner
  override_during = plan
  values = {
    email = "ge-review-runner@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-review-runner@test.iam.gserviceaccount.com"
  }
}

# That no other file grants this account anything is checked by test_review_runner_access.py.
run "the_runner_vm_reports_logs_and_pulls_its_image" {
  command = plan

  assert {
    condition = (
      toset([for grant in google_project_iam_member.review_runner_vm : grant.role]) == toset([
        "roles/batch.agentReporter", "roles/logging.logWriter",
      ])
      && google_artifact_registry_repository_iam_member.review_runner_reads_images.role == "roles/artifactregistry.reader"
      && google_artifact_registry_repository_iam_member.review_runner_reads_images.repository == "ge"
      && alltrue([for grant in google_project_iam_member.review_runner_vm : grant.member == "serviceAccount:ge-review-runner@test.iam.gserviceaccount.com"])
      && google_artifact_registry_repository_iam_member.review_runner_reads_images.member == "serviceAccount:ge-review-runner@test.iam.gserviceaccount.com"
    )
    error_message = "The runner VM's account reports to Batch, writes logs and reads the image repository, and holds nothing else: PR-authored code runs on that VM."
  }
}

run "only_the_batch_worker_starts_a_vm_as_the_runner_account" {
  command = plan

  assert {
    condition = (
      google_service_account_iam_member.worker_uses_review_runner.role == "roles/iam.serviceAccountUser"
      && google_service_account_iam_member.worker_uses_review_runner.member == "serviceAccount:ge-batch-worker@${var.project_id}.iam.gserviceaccount.com"
      && google_service_account_iam_member.worker_uses_review_runner.service_account_id == "projects/test/serviceAccounts/ge-review-runner@test.iam.gserviceaccount.com"
    )
    error_message = "The API submits a runner's Batch job as the Batch worker, which may act as the runner account."
  }
}
