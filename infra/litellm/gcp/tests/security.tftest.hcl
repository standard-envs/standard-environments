mock_provider "google" {}
mock_provider "random" {}

variables {
  project_id               = "ge-security-test"
  openrouter_api_key       = "synthetic-test-only"
  cheaperinference_api_key = "synthetic-ci-test-only"
  catalog_sync_image       = "example.invalid/catalog-sync@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
}

run "catalog_sync_is_scheduled_and_least_privilege" {
  command = apply

  assert {
    condition = (
      google_cloud_scheduler_job.catalog_sync.schedule == "17 */6 * * *" &&
      google_cloud_scheduler_job.catalog_sync.time_zone == "Etc/UTC" &&
      length(google_cloud_scheduler_job.catalog_sync.http_target[0].oauth_token) == 1 &&
      google_service_account.catalog_scheduler.account_id == "ge-litellm-poc-ci-schedule" &&
      google_cloud_scheduler_job.catalog_sync.http_target[0].oauth_token[0].service_account_email == google_service_account.catalog_scheduler.email
    )
    error_message = "Catalog sync must run every six hours using the scheduler identity."
  }

  assert {
    condition = (
      google_cloud_run_v2_job_iam_member.scheduler_runs_catalog_sync.role == "roles/run.invoker" &&
      google_cloud_run_v2_job_iam_member.scheduler_runs_catalog_sync.member == "serviceAccount:${google_service_account.catalog_scheduler.email}"
    )
    error_message = "The scheduler identity must have only the Cloud Run job invocation grant."
  }

  assert {
    condition = (
      length(google_secret_manager_secret_iam_member.catalog_sync_reads) == 2 &&
      toset([
        for grant in google_secret_manager_secret_iam_member.catalog_sync_reads :
        grant.secret_id
        ]) == toset([
        google_secret_manager_secret.gateway["master-key"].id,
        google_secret_manager_secret.gateway["cheaperinference-api-key"].id,
      ]) &&
      alltrue([
        for grant in google_secret_manager_secret_iam_member.catalog_sync_reads :
        grant.role == "roles/secretmanager.secretAccessor" &&
        grant.member == "serviceAccount:${google_service_account.catalog_sync.email}"
      ])
    )
    error_message = "The sync identity must read exactly the master and CheaperInference secrets."
  }

  assert {
    condition = (
      google_cloud_run_v2_job.catalog_sync.template[0].template[0].containers[0].image == var.catalog_sync_image &&
      google_cloud_run_v2_job.catalog_sync.template[0].template[0].service_account == google_service_account.catalog_sync.email &&
      endswith(var.catalog_sync_image, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    )
    error_message = "The catalog sync job must use the configured digest-pinned image."
  }
}

run "database_transport_and_deletion_protection" {
  command = plan

  assert {
    condition = (
      google_sql_database_instance.litellm.deletion_protection &&
      google_sql_database_instance.litellm.settings[0].deletion_protection_enabled
    )
    error_message = "Gateway data requires both Terraform and Cloud SQL API deletion protection."
  }

  assert {
    condition = (
      google_sql_database_instance.litellm.settings[0].connector_enforcement == "REQUIRED" &&
      google_sql_database_instance.litellm.settings[0].ip_configuration[0].ssl_mode == "ENCRYPTED_ONLY" &&
      length(google_sql_database_instance.litellm.settings[0].ip_configuration[0].authorized_networks) == 0
    )
    error_message = "Gateway database connections must use authenticated connectors and encrypted transport without authorized networks."
  }

  assert {
    condition = (
      one([for volume in google_cloud_run_v2_service.gateway.template[0].volumes : volume.name if length(volume.cloud_sql_instance) > 0]) == "cloudsql" &&
      one([for mount in google_cloud_run_v2_service.gateway.template[0].containers[0].volume_mounts : mount.mount_path if mount.name == "cloudsql"]) == "/cloudsql" &&
      google_project_iam_member.gateway_sql_client.role == "roles/cloudsql.client"
    )
    error_message = "Cloud Run must retain its Cloud SQL connector mount and client permission."
  }
}
