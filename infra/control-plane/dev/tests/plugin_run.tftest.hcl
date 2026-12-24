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
  target          = google_service_account.plugin_run
  override_during = plan
  values = {
    email = "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-plugin-run@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.deployer
  override_during = plan
  values = {
    email = "ge-dev-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-deployer@test.iam.gserviceaccount.com"
  }
}

run "the_job_runs_one_task_once_as_its_own_account" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_job.plugin_run.name == "ge-plugin-run"
      && google_cloud_run_v2_job.plugin_run.template[0].task_count == 1
      && google_cloud_run_v2_job.plugin_run.template[0].template[0].max_retries == 0
      && google_cloud_run_v2_job.plugin_run.template[0].template[0].execution_environment == "EXECUTION_ENVIRONMENT_GEN2"
      && google_cloud_run_v2_job.plugin_run.template[0].template[0].service_account == "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    )
    error_message = "One gen2 task, no retries (a retry would rerun the agent on the same secret), as ge-dev-plugin-run."
  }
}

# That it holds no secret role is checked over every .tf file by test_plugin_run_access.py.
run "the_jobs_account_reads_the_cas_and_deletes_only_staging" {
  command = plan

  assert {
    condition = (
      google_project_iam_member.plugin_run_quota.role == "roles/serviceusage.serviceUsageConsumer"
      && toset([for grant in google_storage_bucket_iam_member.plugin_run_cas : grant.role]) == toset([
        "roles/storage.objectViewer", "roles/storage.objectCreator",
      ])
      && strcontains(google_storage_bucket_iam_member.plugin_run_cas_staging.condition[0].expression, "/objects/staging/")
    )
    error_message = "The job's account reads and creates CAS objects and deletes only staging/; its one secret is granted per run by the worker."
  }
}

run "the_worker_runs_the_job_and_the_deployer_releases_it" {
  command = plan

  variables {
    main_vm_enabled = true
  }

  assert {
    condition = (
      toset([for grant in google_cloud_run_v2_job_iam_member.worker_runs_plugin_job : grant.role]) == toset([
        "roles/run.jobsExecutorWithOverrides", "roles/run.viewer",
      ])
      && alltrue([for grant in google_cloud_run_v2_job_iam_member.worker_runs_plugin_job : grant.member == "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"])
    )
    error_message = "The worker may start, read and cancel executions of the job, never change it."
  }

  assert {
    condition = (
      google_cloud_run_v2_job_iam_member.deployer_updates_plugin_job["ge-dev-main"].role == "roles/run.developer"
      && google_service_account_iam_member.deployer_acts_as_plugin_run["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "Each release sets the job's image, which needs the job and its account."
  }

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.deployer_reads_images["ge-dev-main"].repository == "ge"
      && google_artifact_registry_repository_iam_member.deployer_reads_images["ge-dev-main"].role == "roles/artifactregistry.reader"
      && google_artifact_registry_repository_iam_member.deployer_reads_images["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "Cloud Run reads the new image as the caller, so the deployer reads the ge repository."
  }
}

run "the_jobs_account_reads_the_repository_that_holds_its_image" {
  command = plan

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.plugin_run_reads_images.location == "us-east1"
      && google_artifact_registry_repository_iam_member.plugin_run_reads_images.repository == "ge"
      && google_artifact_registry_repository_iam_member.plugin_run_reads_images.role == "roles/artifactregistry.reader"
      && google_artifact_registry_repository_iam_member.plugin_run_reads_images.member == "serviceAccount:ge-dev-plugin-run@test.iam.gserviceaccount.com"
    )
    error_message = "On a Batch VM the plugin-run account pulls the release image itself, from the ge repository."
  }

  assert {
    condition = toset([for grant in google_project_iam_member.plugin_run_batch_vm : grant.role]) == toset([
      "roles/batch.agentReporter", "roles/logging.logWriter",
    ])
    error_message = "The plugin-run account reads images in the ge repository only, never across the project."
  }
}
