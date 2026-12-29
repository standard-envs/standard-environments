mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

variables {
  developers = {}
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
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

override_resource {
  target          = google_service_account.sandbox_baker
  override_during = plan
  values = {
    email = "ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_project_iam_custom_role.sandbox_bake_input_read
  override_during = plan
  values          = { id = "projects/test/roles/geSandboxBakeInputRead" }
}

override_resource {
  target          = google_project_iam_custom_role.sandbox_bake_state
  override_during = plan
  values          = { id = "projects/test/roles/geSandboxBakeState" }
}

override_resource {
  target          = google_project_iam_custom_role.sandbox_bake_deployer
  override_during = plan
  values          = { id = "projects/test/roles/geDevSandboxBakeDeployer" }
}

run "sandbox_bake_job_off_when_main_vm_disabled" {
  command = plan

  variables {
    main_vm_enabled          = false
    zero_enabled             = false
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id               = "sandboxes-test"
        vms_subnetwork                   = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket                   = "test-sandbox-outputs"
        ssh_ca_key_version               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name                 = "poc"
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = (
      length(google_service_account.sandbox_baker) == 0
      && length(google_cloud_run_v2_job.sandbox_bake) == 0
      && length(google_storage_bucket_iam_member.sandbox_baker_reads_input) == 0
      && length(google_storage_bucket_iam_member.sandbox_baker_manages_state) == 0
      && length(google_service_account_iam_member.deployer_acts_as_sandbox_baker) == 0
      && length(google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_failures) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_update_failures) == 0
      && output.sandbox_baker_service_account == null
      && output.sandbox_bake_job == null
      && output.sandbox_bake_region == null
    )
    error_message = "With main_vm_enabled off, no baker SA, bake job, bake IAM or bake alert is planned."
  }
}

run "sandbox_bake_job_off_when_sandbox_settings_disabled" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = false
  }

  assert {
    condition = (
      length(google_service_account.sandbox_baker) == 0
      && length(google_cloud_run_v2_job.sandbox_bake) == 0
      && length(google_storage_bucket_iam_member.sandbox_baker_reads_input) == 0
      && length(google_storage_bucket_iam_member.sandbox_baker_manages_state) == 0
      && length(google_service_account_iam_member.deployer_acts_as_sandbox_baker) == 0
      && length(google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_failures) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_update_failures) == 0
      && output.sandbox_baker_service_account == null
      && output.sandbox_bake_job == null
      && output.sandbox_bake_region == null
    )
    error_message = "With sandbox_settings_enabled off, no baker SA, bake job, bake IAM or bake alert is planned."
  }
}

run "sandbox_bake_job_waits_for_required_sandboxes_outputs_while_creating_baker_sa" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id = "sandboxes-test"
        vms_subnetwork     = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket     = "test-sandbox-outputs"
        ssh_ca_key_version = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name   = "poc"
      }
    }
  }

  assert {
    condition = (
      google_service_account.sandbox_baker["ge-dev-main"].account_id == "ge-dev-sandbox-baker"
      && output.sandbox_baker_service_account == "ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
      && length(google_cloud_run_v2_job.sandbox_bake) == 0
      && length(google_project_iam_custom_role.sandbox_bake_deployer) == 0
      && length(google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_failures) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_update_failures) == 0
      && output.sandbox_bake_job == null
      && output.sandbox_bake_region == null
      && !contains(keys(google_compute_instance.main_vm["ge-dev-main"].metadata), "ge-sandbox-bake-job")
      && !contains(keys(google_compute_instance.main_vm["ge-dev-main"].metadata), "ge-sandbox-bake-region")
    )
    error_message = "Prior sandboxes state without all six bake outputs still creates the baker SA for the sandboxes root while deferring the Cloud Run job, alerts and job metadata."
  }
}

run "sandbox_bake_job_spec_identity_env_and_metadata" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id               = "sandboxes-test"
        vms_subnetwork                   = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket                   = "test-sandbox-outputs"
        ssh_ca_key_version               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name                 = "poc"
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = (
      google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].name == "ge-sandbox-base-bake"
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].location == "us-east1"
      && !google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].deletion_protection
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].task_count == 1
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].parallelism == 1
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].max_retries == 0
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].timeout == "7200s"
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].execution_environment == "EXECUTION_ENVIRONMENT_GEN2"
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].service_account == "ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
    )
    error_message = "The bake job runs as ge-dev-sandbox-baker in us-east1 on Gen2 with 1 task, parallelism 1, 0 retries, 7200s timeout and deletion_protection off."
  }

  assert {
    condition = (
      strcontains(google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].containers[0].image, "@sha256:")
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].containers[0].command == tolist(["python", "/app/scripts/sandbox_bake_job.py"])
      && google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].containers[0].resources[0].limits == tomap({
        cpu    = "1"
        memory = "1Gi"
      })
    )
    error_message = "The bake job starts on a pinned bootstrap image with 1 vCPU, 1 GiB and the sandbox_bake_job.py command."
  }

  assert {
    condition = {
      for entry in google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].template[0].template[0].containers[0].env :
      entry.name => entry.value
      } == {
      GE_RELEASE_BUCKET                   = "${var.project_id}-main-vm-release"
      GE_SANDBOX_PROJECT                  = "sandboxes-test"
      GE_SANDBOX_SUBNETWORK               = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
      GE_SANDBOX_OUTPUTS_BUCKET           = "test-sandbox-outputs"
      GE_SANDBOX_SSH_CA_KEY               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
      GE_SANDBOX_ENVIRONMENT              = "poc"
      GE_SANDBOX_BAKE_EVENTS_SUBSCRIPTION = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      GE_SANDBOX_BAKER_ACCOUNT            = "ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
    }
    error_message = "The bake job carries the exact eight locked environment variables from the release bucket, sandboxes state and baker SA."
  }

  assert {
    condition = (
      google_compute_instance.main_vm["ge-dev-main"].metadata["ge-sandbox-bake-job"] == "ge-sandbox-base-bake"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-sandbox-bake-region"] == "us-east1"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-sandbox-bake-events-subscription"] == "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      && output.sandbox_baker_service_account == "ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
      && output.sandbox_bake_job == "ge-sandbox-base-bake"
      && output.sandbox_bake_region == "us-east1"
    )
    error_message = "Main VM metadata and outputs expose the bake job name and region while retaining the bake events subscription."
  }
}

run "baker_release_bucket_iam_is_exact_object_scoped" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id               = "sandboxes-test"
        vms_subnetwork                   = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket                   = "test-sandbox-outputs"
        ssh_ca_key_version               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name                 = "poc"
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = (
      google_project_iam_custom_role.sandbox_bake_input_read["ge-dev-main"].project == var.project_id
      && google_project_iam_custom_role.sandbox_bake_input_read["ge-dev-main"].permissions == toset(["storage.objects.get"])
      && google_storage_bucket_iam_member.sandbox_baker_reads_input["ge-dev-main"].bucket == "${var.project_id}-main-vm-release"
      && google_storage_bucket_iam_member.sandbox_baker_reads_input["ge-dev-main"].role == google_project_iam_custom_role.sandbox_bake_input_read["ge-dev-main"].id
      && google_storage_bucket_iam_member.sandbox_baker_reads_input["ge-dev-main"].member == "serviceAccount:ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
      && google_storage_bucket_iam_member.sandbox_baker_reads_input["ge-dev-main"].condition[0].expression == "resource.name == \"projects/_/buckets/${var.project_id}-main-vm-release/objects/sandbox-base/input\""
    )
    error_message = "The baker reads only sandbox-base/input in the release bucket, with no list, write or access to release.json or zero.json."
  }

  assert {
    condition = (
      google_project_iam_custom_role.sandbox_bake_state["ge-dev-main"].project == var.project_id
      && google_project_iam_custom_role.sandbox_bake_state["ge-dev-main"].permissions == toset([
        "storage.objects.create",
        "storage.objects.delete",
        "storage.objects.get",
      ])
      && google_storage_bucket_iam_member.sandbox_baker_manages_state["ge-dev-main"].bucket == "${var.project_id}-main-vm-release"
      && google_storage_bucket_iam_member.sandbox_baker_manages_state["ge-dev-main"].role == google_project_iam_custom_role.sandbox_bake_state["ge-dev-main"].id
      && google_storage_bucket_iam_member.sandbox_baker_manages_state["ge-dev-main"].member == "serviceAccount:ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
      && google_storage_bucket_iam_member.sandbox_baker_manages_state["ge-dev-main"].condition[0].expression == "resource.name == \"projects/_/buckets/${var.project_id}-main-vm-release/objects/sandbox-base/state.json\""
    )
    error_message = "The baker creates, reads and deletes only sandbox-base/state.json in the release bucket, with no list and never release.json or zero.json."
  }
}

run "deployer_job_iam_is_scoped_without_delete_or_project_operations" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id               = "sandboxes-test"
        vms_subnetwork                   = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket                   = "test-sandbox-outputs"
        ssh_ca_key_version               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name                 = "poc"
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = (
      google_service_account_iam_member.deployer_acts_as_sandbox_baker["ge-dev-main"].service_account_id == "projects/test/serviceAccounts/ge-dev-sandbox-baker@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.deployer_acts_as_sandbox_baker["ge-dev-main"].role == "roles/iam.serviceAccountUser"
      && google_service_account_iam_member.deployer_acts_as_sandbox_baker["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "The deployer holds serviceAccountUser on ge-dev-sandbox-baker alone."
  }

  assert {
    condition = (
      google_project_iam_custom_role.sandbox_bake_deployer["ge-dev-main"].project == var.project_id
      && google_project_iam_custom_role.sandbox_bake_deployer["ge-dev-main"].permissions == toset([
        "run.executions.get",
        "run.jobs.get",
        "run.jobs.run",
        "run.jobs.update",
      ])
      && google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job["ge-dev-main"].name == "ge-sandbox-base-bake"
      && google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job["ge-dev-main"].location == "us-east1"
      && google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job["ge-dev-main"].role == google_project_iam_custom_role.sandbox_bake_deployer["ge-dev-main"].id
      && google_cloud_run_v2_job_iam_member.deployer_runs_sandbox_bake_job["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "The deployer holds only the four job-scoped Run permissions on ge-sandbox-base-bake, with no delete or project-wide run.operations.get."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.deployer_writes_release["ge-dev-main"].bucket == "${var.project_id}-main-vm-release"
      && google_storage_bucket_iam_member.deployer_writes_release["ge-dev-main"].role == "roles/storage.objectUser"
      && google_artifact_registry_repository_iam_member.deployer_reads_images["ge-dev-main"].repository == "ge"
      && google_artifact_registry_repository_iam_member.deployer_reads_images["ge-dev-main"].role == "roles/artifactregistry.reader"
    )
    error_message = "The deployer retains its existing release-bucket objectUser and ge repository reader grants."
  }
}

run "failed_bake_execution_and_update_reach_the_operator" {
  command = plan

  variables {
    main_vm_enabled          = true
    sandbox_settings_enabled = true
    alert_email              = "ops@example.com"
  }

  override_resource {
    target          = google_monitoring_notification_channel.alerts
    override_during = plan
    values = {
      id = "projects/test/notificationChannels/ops"
    }
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id               = "sandboxes-test"
        vms_subnetwork                   = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        outputs_bucket                   = "test-sandbox-outputs"
        ssh_ca_key_version               = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name                 = "poc"
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].filter == "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"ge-sandbox-base-bake\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.label.result = \"failed\""
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 0
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].duration == "0s"
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "300s"
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
      && google_monitoring_alert_policy.sandbox_bake_failures["ge-dev-main"].alert_strategy[0].auto_close == "1800s"
    )
    error_message = "A failed or timed-out ge-sandbox-base-bake execution emails the operator."
  }

  assert {
    condition = (
      google_monitoring_alert_policy.sandbox_bake_update_failures["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
      && google_monitoring_alert_policy.sandbox_bake_update_failures["ge-dev-main"].conditions[0].condition_matched_log[0].filter == join(" AND ", [
        "resource.type=\"cloud_run_job\"",
        "resource.labels.job_name=\"ge-sandbox-base-bake\"",
        "logName=(\"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Factivity\" OR \"projects/${var.project_id}/logs/cloudaudit.googleapis.com%2Fsystem_event\")",
        "protoPayload.methodName=~\"Jobs[.](UpdateJob|ReplaceJob)$\"",
        "(protoPayload.status.code>0 OR severity>=ERROR)",
      ])
      && !strcontains(google_monitoring_alert_policy.sandbox_bake_update_failures["ge-dev-main"].conditions[0].condition_matched_log[0].filter, "RunJob")
      && google_monitoring_alert_policy.sandbox_bake_update_failures["ge-dev-main"].alert_strategy[0].notification_rate_limit[0].period == "300s"
      && google_monitoring_alert_policy.sandbox_bake_update_failures["ge-dev-main"].alert_strategy[0].auto_close == "1800s"
    )
    error_message = "A failed ge-sandbox-base-bake update in Admin Activity or System Event audit logs emails the operator without matching DATA_WRITE RunJob in activity logs."
  }
}
