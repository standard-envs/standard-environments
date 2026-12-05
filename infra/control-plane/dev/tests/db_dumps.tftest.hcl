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
  target          = google_service_account.db_dump
  override_during = plan
  values = {
    email = "ge-dev-db-dump@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-db-dump@test.iam.gserviceaccount.com"
  }
}

run "the_dump_account_reads_the_database_and_nothing_else" {
  command = plan

  assert {
    condition = (
      google_sql_user.db_dump.type == "CLOUD_IAM_SERVICE_ACCOUNT"
      && google_sql_user.db_dump.name == "ge-dev-db-dump@test.iam"
      && length(coalesce(google_sql_user.db_dump.database_roles, [])) == 0
    )
    error_message = "The dump account's database user is an IAM user with no roles; grant_db_dump.sql gives it SELECT."
  }

  assert {
    condition = toset([for binding in google_project_iam_member.db_dump_cloud_sql : binding.role]) == toset([
      "roles/cloudsql.client", "roles/cloudsql.instanceUser",
    ])
    error_message = "The dump account connects through the proxy with IAM login, and holds no other project role."
  }
}

run "only_the_operator_acts_as_the_dump_account" {
  command = plan

  assert {
    condition = (
      google_service_account_iam_member.db_dump_operator.role == "roles/iam.serviceAccountTokenCreator"
      && google_service_account_iam_member.db_dump_operator.member == var.operator_impersonator_member
      && google_service_account_iam_member.db_dump_operator.service_account_id == google_service_account.db_dump.name
    )
    error_message = "The operator's Mac impersonates the dump account for the nightly local dump."
  }
}
