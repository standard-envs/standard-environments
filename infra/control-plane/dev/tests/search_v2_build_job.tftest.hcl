mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values          = { name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github" }
}

override_resource {
  target          = module.ge_database.google_service_account.runtime
  override_during = plan
  values = {
    email = "ge-dev-runtime@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-runtime@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = module.ge_database.google_sql_database_instance.this
  override_during = plan
  values          = { connection_name = "test:us-east1:ge-dev-pg" }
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
  target          = google_service_account.search_v2_builder
  override_during = plan
  values = {
    email = "ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_project_iam_custom_role.search_v2_cas
  override_during = plan
  values          = { id = "projects/test/roles/geSearchV2Cas" }
}

override_resource {
  target          = google_project_iam_custom_role.search_v2_execution
  override_during = plan
  values          = { id = "projects/test/roles/geSearchV2Execution" }
}

run "build_job" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_job.search_v2_build["ge-dev-main"].name == "ge-search-v2-build"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].location == "us-east1"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].task_count == 1
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].parallelism == 1
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].max_retries == 0
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].timeout == "600s"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].execution_environment == "EXECUTION_ENVIRONMENT_GEN2"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].service_account == "ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
    )
    error_message = "One Gen2 task must run as the builder without automatic retries."
  }

  assert {
    condition = (
      google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].containers[0].resources[0].limits == tomap({ cpu = "2", memory = "4Gi" })
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].containers[0].command == tolist(["python", "-m", "ge_worker.search_v2_build_job"])
      && strcontains(google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].containers[0].image, "@sha256:")
    )
    error_message = "Run the publisher with 2 vCPU and 4 GiB on a digest-pinned image."
  }

  assert {
    condition = (
      google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].vpc_access[0].egress == "PRIVATE_RANGES_ONLY"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].vpc_access[0].network_interfaces[0].network == "ge-dev-app"
      && google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].vpc_access[0].network_interfaces[0].subnetwork == "ge-dev-app"
    )
    error_message = "The builder must reach the private Cloud SQL address through the app subnet."
  }

  assert {
    condition = {
      for entry in google_cloud_run_v2_job.search_v2_build["ge-dev-main"].template[0].template[0].containers[0].env :
      entry.name => entry.value
      } == {
      GE_API_DATABASE_URL                 = "postgresql+asyncpg://ge-dev-search-v2-builder%40test.iam@/ge"
      GE_API_CLOUD_SQL_INSTANCE           = "test:us-east1:ge-dev-pg"
      GE_API_CLOUD_SQL_IP_TYPE            = "private"
      GE_ENVIRONMENT_NAME                 = "prod"
      GE_IDENTITY__BACKEND                = "oidc"
      GE_STORAGE__BACKEND                 = "gcs"
      GE_STORAGE__BUCKET                  = "${var.project_id}-cas"
      GE_STORAGE__PROJECT                 = var.project_id
      GE_STORAGE__SIGNING_SERVICE_ACCOUNT = "ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
    }
    error_message = "Connect as the dedicated IAM user and publish to the shared CAS."
  }

  assert {
    condition = (
      google_service_account.search_v2_builder["ge-dev-main"].account_id == "ge-dev-search-v2-builder"
      && google_sql_user.search_v2_builder["ge-dev-main"].name == "ge-dev-search-v2-builder@test.iam"
      && google_sql_user.search_v2_builder["ge-dev-main"].type == "CLOUD_IAM_SERVICE_ACCOUNT"
      && length(coalesce(google_sql_user.search_v2_builder["ge-dev-main"].database_roles, [])) == 0
      && output.search_v2_builder_database_user == "ge-dev-search-v2-builder@test.iam"
      && toset([for grant in google_project_iam_member.search_v2_builder : grant.role if grant.member == "serviceAccount:ge-dev-search-v2-builder@test.iam.gserviceaccount.com"]) == toset([
        "roles/cloudsql.client", "roles/cloudsql.instanceUser", "roles/serviceusage.serviceUsageConsumer"
      ])
    )
    error_message = "The builder needs IAM login and project quota without elevated SQL roles."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.search_v2_builder["ge-dev-main"].bucket == "${var.project_id}-cas"
      && google_storage_bucket_iam_member.search_v2_builder["ge-dev-main"].member == "serviceAccount:ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
      && google_storage_bucket_iam_member.search_v2_builder["ge-dev-main"].role == "projects/test/roles/geSearchV2Cas"
      && google_project_iam_custom_role.search_v2_cas["ge-dev-main"].permissions == toset(["storage.objects.get", "storage.objects.list", "storage.objects.create"])
    )
    error_message = "CAS uploads require listing, deduplication and creation without deletion."
  }

  assert {
    condition = (
      google_compute_instance.main_vm["ge-dev-main"].metadata["ge-search-v2-build-job"] == "ge-search-v2-build"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-search-v2-build-region"] == "us-east1"
      && output.search_v2_build_job == "ge-search-v2-build"
      && output.search_v2_build_region == "us-east1"
      && google_cloud_run_v2_job_iam_member.runtime_runs_search_v2["ge-dev-main"].name == "ge-search-v2-build"
      && google_cloud_run_v2_job_iam_member.runtime_runs_search_v2["ge-dev-main"].role == "roles/run.invoker"
      && google_cloud_run_v2_job_iam_member.runtime_runs_search_v2["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
      && google_project_iam_custom_role.search_v2_execution["ge-dev-main"].permissions == toset(["run.executions.get", "run.executions.cancel"])
      && google_cloud_run_v2_job_iam_member.runtime_follows_search_v2["ge-dev-main"].name == "ge-search-v2-build"
      && google_cloud_run_v2_job_iam_member.runtime_follows_search_v2["ge-dev-main"].location == "us-east1"
      && google_cloud_run_v2_job_iam_member.runtime_follows_search_v2["ge-dev-main"].role == "projects/test/roles/geSearchV2Execution"
      && google_cloud_run_v2_job_iam_member.runtime_follows_search_v2["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
      && google_cloud_run_v2_job_iam_member.deployer_updates_search_v2["ge-dev-main"].name == "ge-search-v2-build"
      && google_cloud_run_v2_job_iam_member.deployer_updates_search_v2["ge-dev-main"].role == "roles/run.developer"
      && google_cloud_run_v2_job_iam_member.deployer_updates_search_v2["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.deployer_acts_as_search_v2_builder["ge-dev-main"].service_account_id == "projects/test/serviceAccounts/ge-dev-search-v2-builder@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.deployer_acts_as_search_v2_builder["ge-dev-main"].role == "roles/iam.serviceAccountUser"
      && google_service_account_iam_member.deployer_acts_as_search_v2_builder["ge-dev-main"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "Deploy updates the job named in VM metadata and the runtime can invoke it."
  }
}

run "no_job_without_main" {
  command = plan
  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }
  assert {
    condition = (
      length(google_cloud_run_v2_job.search_v2_build) == 0
      && length(google_service_account.search_v2_builder) == 0
      && length(google_sql_user.search_v2_builder) == 0
      && length(google_project_iam_member.search_v2_builder) == 0
      && length(google_storage_bucket_iam_member.search_v2_builder) == 0
      && length(google_project_iam_custom_role.search_v2_cas) == 0
      && length(google_cloud_run_v2_job_iam_member.runtime_runs_search_v2) == 0
      && length(google_project_iam_custom_role.search_v2_execution) == 0
      && length(google_cloud_run_v2_job_iam_member.runtime_follows_search_v2) == 0
      && length(google_cloud_run_v2_job_iam_member.deployer_updates_search_v2) == 0
      && length(google_service_account_iam_member.deployer_acts_as_search_v2_builder) == 0
      && output.search_v2_builder_database_user == null
      && output.search_v2_build_job == null
      && output.search_v2_build_region == null
    )
    error_message = "Disabling the VM must omit the job, builder and grants."
  }
}
