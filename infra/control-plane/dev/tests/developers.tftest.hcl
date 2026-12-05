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
  target          = google_service_account.developer
  override_during = plan
  values = {
    email = "ge-dev-ada@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-ada@test.iam.gserviceaccount.com"
  }
}

variables {
  developers = { ada = "user:ada@example.com" }
}

run "one_row_gives_a_developer_the_shared_backend_and_nothing_more" {
  command = plan

  assert {
    condition     = google_service_account.developer["ada"].account_id == "ge-dev-ada"
    error_message = "A row named ada owns the account ge-dev-ada."
  }

  assert {
    condition = toset([for binding in google_project_iam_member.developer : binding.role]) == toset([
      "roles/cloudsql.client", "roles/cloudsql.instanceUser", "roles/serviceusage.serviceUsageConsumer",
    ])
    error_message = "A developer connects to Cloud SQL and bills quota to the project, and holds no other project role."
  }

  assert {
    condition = (
      google_sql_user.developer["ada"].type == "CLOUD_IAM_SERVICE_ACCOUNT"
      && google_sql_user.developer["ada"].name == "ge-dev-ada@test.iam"
      && length(coalesce(google_sql_user.developer["ada"].database_roles, [])) == 0
    )
    error_message = "A developer's database user is an IAM user with no roles; grant_developer.sql gives it DML."
  }

  # Each prefix expression is one condition block per resource, pinned exactly in main_vm.tftest.hcl;
  # a row only adds a key to that resource and cannot change its expression.
  assert {
    condition = (
      google_storage_bucket_iam_member.developer_cas["ada"].role == "projects/${var.project_id}/roles/gePocCasRuntime"
      && google_storage_bucket_iam_member.cas_staging_delete["developer-ada"].condition[0].title == "cas-staging-delete"
      && google_storage_bucket_iam_member.main_vm_plugin_run_cleanup["developer-ada"].condition[0].title == "api-plugin-run-cleanup"
      && google_storage_bucket_iam_member.developer_vault["ada"].role == "roles/storage.objectAdmin"
      && google_kms_crypto_key_iam_member.developer_vault["ada"].role == "roles/cloudkms.cryptoKeyEncrypterDecrypter"
    )
    error_message = "A developer holds the runtime's artifact, staging-delete and vault access."
  }
}

run "only_the_developers_own_login_acts_as_their_account" {
  command = plan

  assert {
    condition = (
      google_service_account_iam_member.developer_login["ada"].member == "user:ada@example.com"
      && google_service_account_iam_member.developer_login["ada"].service_account_id == google_service_account.developer["ada"].name
      && google_service_account_iam_member.developer_signs_urls["ada"].member == "serviceAccount:ge-dev-ada@test.iam.gserviceaccount.com"
    )
    error_message = "A developer's login, and the account itself for URL signing, are the only actors added."
  }
}

run "no_row_creates_nothing" {
  command = plan

  variables {
    developers = {}
  }

  assert {
    condition     = length(google_service_account.developer) == 0 && length(google_project_iam_member.developer) == 0
    error_message = "An empty developers map provisions no identity."
  }
}
