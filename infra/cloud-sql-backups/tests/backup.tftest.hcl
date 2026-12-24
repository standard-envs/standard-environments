mock_provider "google" {}

variables {
  source_project_id       = "source-project"
  backup_project_id       = "backup-project"
  bucket_name             = "test-backup-bucket"
  location                = "us-east1"
  storage_class           = "STANDARD"
  soft_delete_seconds     = 604800
  export_initiator_member = "user:export@example.com"
  backup_reader_member    = "user:reader@example.com"
}

override_data {
  target          = data.google_sql_database_instance.source["ge-dev-pg"]
  override_during = plan
  values = {
    service_account_email_address = "ge-sql@example.iam.gserviceaccount.com"
  }
}

override_data {
  target          = data.google_sql_database_instance.source["ge-litellm-poc-pg"]
  override_during = plan
  values = {
    service_account_email_address = "gateway-sql@example.iam.gserviceaccount.com"
  }
}

override_data {
  target          = data.google_sql_database_instance.source["ge-refinement-pg"]
  override_during = plan
  values = {
    service_account_email_address = "refinement-sql@example.iam.gserviceaccount.com"
  }
}

run "separate_project_and_create_only_writers" {
  command = plan

  assert {
    condition = (
      google_storage_bucket.exports.project == "backup-project" &&
      google_storage_bucket.exports.name == "test-backup-bucket" &&
      google_storage_bucket.exports.uniform_bucket_level_access &&
      google_storage_bucket.exports.public_access_prevention == "enforced" &&
      !google_storage_bucket.exports.force_destroy &&
      google_storage_bucket.exports.soft_delete_policy[0].retention_duration_seconds == 604800 &&
      length(google_storage_bucket.exports.lifecycle_rule) == 0
    )
    error_message = "The independent private bucket cannot destroy existing objects or schedule deletes."
  }

  assert {
    condition = (
      toset(keys(data.google_sql_database_instance.source)) == toset(["ge-dev-pg", "ge-litellm-poc-pg", "ge-refinement-pg"]) &&
      alltrue([for instance in data.google_sql_database_instance.source : instance.project == "source-project"]) &&
      toset([for binding in google_storage_bucket_iam_member.exporter : binding.member]) == toset([
        "serviceAccount:ge-sql@example.iam.gserviceaccount.com",
        "serviceAccount:gateway-sql@example.iam.gserviceaccount.com",
        "serviceAccount:refinement-sql@example.iam.gserviceaccount.com",
      ]) &&
      alltrue([for binding in google_storage_bucket_iam_member.exporter : binding.role == "roles/storage.objectCreator" && binding.bucket == "test-backup-bucket"])
    )
    error_message = "Only the SQL instance service accounts can create objects, not read or delete them."
  }

  assert {
    condition = (
      toset([for binding in google_storage_bucket_iam_member.reader : binding.role]) == toset(["roles/storage.bucketViewer", "roles/storage.objectViewer"]) &&
      alltrue([for binding in google_storage_bucket_iam_member.reader : binding.member == "user:reader@example.com" && binding.bucket == "test-backup-bucket"]) &&
      toset(google_project_iam_custom_role.reader_project.permissions) == toset(["resourcemanager.projects.get"]) &&
      google_project_iam_member.reader_project.project == "backup-project" &&
      google_project_iam_member.reader_project.member == "user:reader@example.com"
    )
    error_message = "An independent reader verifies the backup without write privileges; project metadata grants are only in the backup project."
  }
}

run "same_project_is_rejected" {
  command = plan
  variables {
    backup_project_id = "source-project"
  }
  expect_failures = [var.backup_project_id]
}

run "same_principal_is_rejected" {
  command = plan
  variables {
    backup_reader_member = "user:export@example.com"
  }
  expect_failures = [var.backup_reader_member]
}

run "case_does_not_distinguish_users" {
  command = plan
  variables {
    backup_reader_member = "user:Export@EXAMPLE.com"
  }
  expect_failures = [var.backup_reader_member]
}

run "case_does_not_distinguish_instance_accounts" {
  command = plan
  variables {
    backup_reader_member = "serviceAccount:GE-sql@backup-project.iam.gserviceaccount.com"
  }
  override_data {
    target          = data.google_sql_database_instance.source["ge-dev-pg"]
    override_during = plan
    values = {
      service_account_email_address = "ge-sql@backup-project.iam.gserviceaccount.com"
    }
  }
  expect_failures = [google_storage_bucket.exports]
}

run "shared_instance_identity_gets_one_binding" {
  command = plan

  override_data {
    target          = data.google_sql_database_instance.source["ge-litellm-poc-pg"]
    override_during = plan
    values = {
      service_account_email_address = "ge-sql@example.iam.gserviceaccount.com"
    }
  }

  override_data {
    target          = data.google_sql_database_instance.source["ge-refinement-pg"]
    override_during = plan
    values = {
      service_account_email_address = "ge-sql@example.iam.gserviceaccount.com"
    }
  }

  assert {
    condition     = length(google_storage_bucket_iam_member.exporter) == 1
    error_message = "A shared SQL account receives one IAM binding, not competing copies."
  }
}

run "source_sql_identity_cannot_read_backups" {
  command = plan

  variables {
    backup_reader_member = "serviceAccount:ge-sql@backup-project.iam.gserviceaccount.com"
  }

  override_data {
    target          = data.google_sql_database_instance.source["ge-dev-pg"]
    override_during = plan
    values = {
      service_account_email_address = "ge-sql@backup-project.iam.gserviceaccount.com"
    }
  }

  expect_failures = [google_storage_bucket.exports]
}

run "source_managed_service_agent_is_not_a_reader" {
  command = plan

  variables {
    backup_reader_member = "serviceAccount:service-123456@gcp-sa-cloud-sql.iam.gserviceaccount.com"
  }

  expect_failures = [var.backup_reader_member]
}

run "backup_project_service_account_can_read" {
  command = plan

  variables {
    backup_reader_member = "serviceAccount:restore-reader@backup-project.iam.gserviceaccount.com"
  }

  assert {
    condition = alltrue([
      for binding in google_storage_bucket_iam_member.reader :
      binding.member == "serviceAccount:restore-reader@backup-project.iam.gserviceaccount.com"
    ])
    error_message = "An explicitly chosen backup-project service account can verify backups."
  }
}
