mock_provider "google" {}

override_resource {
  target          = google_service_account.runner
  override_during = plan
  values = {
    email = "ge-batch-runner@test-project.iam.gserviceaccount.com"
    name  = "projects/test-project/serviceAccounts/ge-batch-runner@test-project.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.worker
  override_during = plan
  values = {
    email = "ge-batch-worker@test-project.iam.gserviceaccount.com"
    name  = "projects/test-project/serviceAccounts/ge-batch-worker@test-project.iam.gserviceaccount.com"
  }
}

# The expected repositories are written out, so one dropped from the shared list fails here.
run "the_runner_and_worker_read_each_repository_a_trial_pulls_from" {
  command = plan

  variables {
    job_identity_canaries = []
  }

  assert {
    condition = (
      toset([for grant in google_artifact_registry_repository_iam_member.runner_reads_images : [grant.member, grant.location, grant.repository, grant.role]]) ==
      toset([for repository in ["ge", "ge-runner-validate-output", "ge-source-mirror"] : [
        "serviceAccount:ge-batch-runner@test-project.iam.gserviceaccount.com", "us-east1", repository, "roles/artifactregistry.reader",
      ]])
    )
    error_message = "The Batch VM pulls task images and the sidecar, its own runner image, and mirrored Docker Hub sources."
  }

  assert {
    condition = (
      toset([for grant in google_artifact_registry_repository_iam_member.worker_reads_images : [grant.member, grant.location, grant.repository, grant.role]]) ==
      toset([for repository in ["ge", "ge-runner-validate-output", "ge-source-mirror"] : [
        "serviceAccount:ge-batch-worker@test-project.iam.gserviceaccount.com", "us-east1", repository, "roles/artifactregistry.reader",
      ]])
    )
    error_message = "The worker resolves the runner image and sizes every image a job stages, mirrored ones included."
  }

  # Exact sets: a role that reads every repository, under any name, fails here until it is listed.
  assert {
    condition = (
      toset([for grant in google_project_iam_member.runner_roles : grant.role]) == toset([
        "roles/batch.agentReporter", "roles/logging.logWriter", "roles/serviceusage.serviceUsageConsumer",
      ])
      && toset([for grant in google_project_iam_member.worker_roles : grant.role]) == toset([
        "roles/batch.jobsEditor", "roles/logging.viewer", "roles/secretmanager.viewer", "roles/serviceusage.serviceUsageConsumer",
      ])
    )
    error_message = "The runner and the worker read images by repository, never across the project."
  }

  assert {
    condition     = length(google_artifact_registry_repository_iam_member.canary_runner_reads_images) == 0
    error_message = "With no canary there is no canary account to grant."
  }
}

run "each_canary_reads_what_the_shared_runner_reads" {
  command = plan

  variables {
    job_identity_canaries = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
  }

  override_resource {
    target          = google_service_account.canary_runner["11111111-1111-4111-8111-111111111111"]
    override_during = plan
    values = {
      email = "first-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/first-runner@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_service_account.canary_runner["22222222-2222-4222-8222-222222222222"]
    override_during = plan
    values = {
      email = "second-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/second-runner@test-project.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      toset([for grant in google_artifact_registry_repository_iam_member.canary_runner_reads_images : [grant.member, grant.location, grant.repository, grant.role]]) ==
      toset([for pair in setproduct(["first-runner", "second-runner"], ["ge", "ge-runner-validate-output", "ge-source-mirror"]) : [
        "serviceAccount:${pair[0]}@test-project.iam.gserviceaccount.com", "us-east1", pair[1], "roles/artifactregistry.reader",
      ]])
    )
    error_message = "A canary runs the same phases as the shared runner, so each one reads the same repositories."
  }
}

# A project whose runner image sits in `ge` has no other repository, and a grant on a missing one fails.
run "a_project_without_a_runner_builder_grants_only_its_own_repositories" {
  command = plan

  variables {
    job_identity_canaries     = []
    runner_image_repositories = []
  }

  assert {
    condition = alltrue([
      for grants in [
        google_artifact_registry_repository_iam_member.runner_reads_images,
        google_artifact_registry_repository_iam_member.worker_reads_images,
      ] : toset([for grant in grants : grant.repository]) == toset(["ge", "ge-source-mirror"])
    ])
    error_message = "Without a runner builder the grants name only the repositories this root creates."
  }
}
