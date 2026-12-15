mock_provider "google" {}

run "default_leaves_legacy_jobs_running" {
  command = plan

  # The root's own tfvars may name a live canary; these runs state the inputs they assume.
  variables {
    job_identity_canaries          = []
    retain_canary_job_objects_role = false
  }

  assert {
    condition = (
      length(output.canary_runner_service_accounts) == 0 &&
      length(google_storage_managed_folder.canary_job) == 0 &&
      length(google_project_iam_custom_role.canary_job_objects) == 0 &&
      google_storage_bucket_iam_member.runner_batch_write["jobs_scratch"].role == "roles/storage.objectAdmin" &&
      google_storage_bucket_iam_member.runner_batch_write["jobs_scratch"].condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-batch/objects/jobs/\")"
    )
    error_message = "Empty canary settings leave the legacy shared writer grant in effect."
  }
}

run "retains_the_unbound_role_between_canaries" {
  command = plan

  variables {
    job_identity_canaries          = []
    retain_canary_job_objects_role = true
  }

  assert {
    condition = (
      length(google_project_iam_custom_role.canary_job_objects) == 1 &&
      length(google_service_account.canary_runner) == 0 &&
      length(google_storage_managed_folder.canary_job) == 0 &&
      length(google_storage_managed_folder_iam_member.canary_job_objects) == 0 &&
      length(output.canary_runner_service_accounts) == 0
    )
    error_message = "Role retention reserves the role ID without provisioning a job or granting access."
  }
}

run "each_job_gets_its_own_folder_and_account" {
  command = plan

  variables {
    job_identity_canaries = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"]
  }

  override_resource {
    target          = google_service_account.worker
    override_during = plan
    values = {
      email = "ge-batch-worker@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/ge-batch-worker@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_project_iam_custom_role.canary_job_objects[0]
    override_during = plan
    values          = { id = "projects/test-project/roles/geBatchJobObjects" }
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
    condition = tomap(output.canary_runner_service_accounts) == tomap({
      "11111111-1111-4111-8111-111111111111" = "first-runner@test-project.iam.gserviceaccount.com"
      "22222222-2222-4222-8222-222222222222" = "second-runner@test-project.iam.gserviceaccount.com"
    })
    error_message = "The worker receives the mapping from each UUID to its dedicated account."
  }

  assert {
    condition = (
      length(distinct([for account in google_service_account.canary_runner : account.account_id])) == 2 &&
      google_project_iam_custom_role.canary_job_objects[0].permissions == toset([
        "storage.objects.create", "storage.objects.delete", "storage.objects.get", "storage.objects.list",
      ]) &&
      alltrue([
        for id, email in output.canary_runner_service_accounts :
        google_storage_managed_folder.canary_job[id].name == "jobs/${id}/" &&
        google_storage_managed_folder.canary_job[id].force_destroy &&
        google_storage_managed_folder_iam_member.canary_job_objects[id].managed_folder == "jobs/${id}/" &&
        google_storage_managed_folder_iam_member.canary_job_objects[id].bucket == "${var.project_id}-batch" &&
        google_storage_managed_folder_iam_member.canary_job_objects[id].role == "projects/test-project/roles/geBatchJobObjects" &&
        google_storage_managed_folder_iam_member.canary_job_objects[id].member == "serviceAccount:${email}"
      ])
    )
    error_message = "Each VM account can read, list and overwrite objects in its own folder, whose retirement preserves objects."
  }

  assert {
    condition = alltrue([
      for id, email in output.canary_runner_service_accounts :
      google_service_account_iam_member.worker_uses_canary_runner[id].service_account_id == "projects/test-project/serviceAccounts/${email}" &&
      google_service_account_iam_member.worker_uses_canary_runner[id].role == "roles/iam.serviceAccountUser" &&
      google_service_account_iam_member.worker_uses_canary_runner[id].member == "serviceAccount:ge-batch-worker@test-project.iam.gserviceaccount.com" &&
      google_storage_bucket_iam_member.canary_cas_read[id].role == "roles/storage.objectViewer" &&
      google_storage_bucket_iam_member.canary_cas_read[id].bucket == "${var.project_id}-cas" &&
      google_storage_bucket_iam_member.canary_cas_read[id].member == "serviceAccount:${email}" &&
      google_storage_bucket_iam_member.canary_cas_trees[id].role == "roles/storage.objectCreator" &&
      google_storage_bucket_iam_member.canary_cas_trees[id].bucket == "${var.project_id}-cas" &&
      google_storage_bucket_iam_member.canary_cas_trees[id].member == "serviceAccount:${email}" &&
      google_storage_bucket_iam_member.canary_cas_trees[id].condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/sha256/\")"
    ])
    error_message = "The worker can act as each VM account. VM accounts read CAS and create SHA-256 objects there."
  }
}

run "canary_accounts_hold_no_project_wide_storage_role" {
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

  # An exact set, not a "roles/storage" deny-list: a basic role such as editor reaches buckets too.
  # A new runner project role fails here until its storage reach is checked and listed.
  assert {
    condition = (
      toset([for grant in google_project_iam_member.canary_runner_roles : [grant.member, grant.role]]) ==
      setproduct(
        toset([for id in var.job_identity_canaries : "serviceAccount:${google_service_account.canary_runner[id].email}"]),
        toset([
          "roles/artifactregistry.reader",
          "roles/batch.agentReporter",
          "roles/logging.logWriter",
          "roles/serviceusage.serviceUsageConsumer",
        ]),
      )
    )
    error_message = "Each canary VM account must receive exactly the four runner project roles, with no project-wide storage access."
  }
}

run "canary_inputs_cannot_name_other_prefixes" {
  command = plan

  variables {
    job_identity_canaries = ["11111111-1111-4111-8111-111111111111/agent"]
  }

  expect_failures = [var.job_identity_canaries]
}
