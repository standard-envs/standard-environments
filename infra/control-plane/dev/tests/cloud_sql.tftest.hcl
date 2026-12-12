mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

run "dev_database_contract" {
  command = plan

  override_resource {
    target          = google_iam_workload_identity_pool.github_migrations
    override_during = plan
    values = {
      name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
    }
  }

  assert {
    condition     = module.ge_database.database_version == "POSTGRES_18"
    error_message = "GE dev must stay on PostgreSQL 18."
  }

  assert {
    condition     = module.ge_database.tier == "db-custom-2-13312"
    error_message = "GE dev must keep the approved 2 vCPU / 13 GiB tier."
  }

  assert {
    condition     = module.ge_database.initial_disk_size_gb == 20
    error_message = "GE dev must keep the approved 20 GiB starting disk."
  }

  assert {
    condition     = module.ge_database.availability_type == "ZONAL"
    error_message = "GE dev should not pay for regional HA until the production split."
  }

  assert {
    condition     = one(google_service_networking_connection.app.reserved_peering_ranges) == "ge-dev-app-sql"
    error_message = "The database's private range must be reserved on the app network."
  }

  assert {
    condition     = google_compute_global_address.sql_private_range.address == "10.124.0.0" && google_compute_global_address.sql_private_range.prefix_length == 20
    error_message = "The database's private range must stay clear of the app, Temporal and batch ranges."
  }

  assert {
    condition     = module.ge_database.instance_name == "ge-dev-pg"
    error_message = "GE must use its own instance, never the LiteLLM instance."
  }

  assert {
    condition     = module.ge_database.idle_in_transaction_session_timeout_ms == "600000"
    error_message = "GE dev must end a session left idle in a transaction after 10 minutes."
  }

  assert {
    condition     = module.ge_database.log_lock_waits == "on"
    error_message = "GE dev must log lock waits exceeding deadlock_timeout."
  }

  assert {
    condition     = module.ge_database.database_collation == "en_US.UTF8"
    error_message = "GE dev must use the libc collation compatible with the local GE source database."
  }

  assert {
    condition = google_iam_workload_identity_pool_provider.github_migrations.attribute_condition == join(" && ", [
      "assertion.repository == 'davidbzyk/general-environments'",
      "assertion.repository_id == '1338716389'",
      "assertion.repository_owner_id == '130847618'",
      "assertion.event_name in ['workflow_dispatch', 'workflow_run', 'schedule']",
      "(assertion.actor_id == '130847618' || assertion.event_name == 'schedule')",
      "assertion.ref == 'refs/heads/main'",
      "assertion.sub == 'repo:davidbzyk@130847618/general-environments@1338716389:environment:database-migration-dev'",
      "assertion.workflow_ref == 'davidbzyk/general-environments/.github/workflows/migrate-database.yml@refs/heads/main'",
    ])
    error_message = "Migration OIDC must bind the immutable repository, protected environment, and main workflow."
  }

  assert {
    condition     = google_iam_workload_identity_pool_provider.github_migrations.attribute_mapping["attribute.workflow_ref"] == "assertion.workflow_ref"
    error_message = "Migration OIDC must map the claim emitted for a directly dispatched workflow."
  }

  assert {
    condition     = google_service_account_iam_member.github_migrator.role == "roles/iam.workloadIdentityUser"
    error_message = "GitHub must receive federation access only on the existing migrator service account."
  }

  assert {
    condition     = google_service_account_iam_member.github_migrator.member == "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github_migrations.name}/attribute.repository_id/${var.github_repository_id}"
    error_message = "Migration federation must grant only the immutable repository-ID principal."
  }
}
