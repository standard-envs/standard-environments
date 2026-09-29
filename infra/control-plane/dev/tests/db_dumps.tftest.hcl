mock_provider "google" {}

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
  }
}

override_resource {
  target          = google_service_account.db_dump_schedule
  override_during = plan
  values = {
    email = "ge-dev-db-dump-schedule@test.iam.gserviceaccount.com"
  }
}

run "the_bucket_never_deletes_a_dump_on_its_own" {
  command = plan

  assert {
    condition = (
      length(google_storage_bucket.db_dumps.lifecycle_rule) == 0
      && length(google_storage_bucket.db_dumps.retention_policy) == 0
    )
    error_message = "No lifecycle rule deletes a dump, and no retention policy makes one undeletable."
  }

  assert {
    condition = (
      google_storage_bucket.db_dumps.versioning[0].enabled
      && google_storage_bucket.db_dumps.soft_delete_policy[0].retention_duration_seconds == 7776000
    )
    error_message = "An overwritten or deleted dump stays recoverable: versioning on, soft delete at its 90-day maximum."
  }

  assert {
    condition = (
      google_storage_bucket.db_dumps.name == "general-envs-poc-20260824-db-dumps"
      && google_storage_bucket.db_dumps.storage_class == "ARCHIVE"
      && google_storage_bucket.db_dumps.public_access_prevention == "enforced"
      && google_storage_bucket.db_dumps.uniform_bucket_level_access
      && !google_storage_bucket.db_dumps.force_destroy
    )
    error_message = "The dump bucket is private, ARCHIVE class, and never force-destroyed."
  }
}

run "the_dump_account_reads_the_database_and_only_creates_objects" {
  command = plan

  assert {
    condition = (
      google_storage_bucket_iam_member.db_dump_creates.bucket == google_storage_bucket.db_dumps.name
      && google_storage_bucket_iam_member.db_dump_creates.role == "roles/storage.objectCreator"
      && google_storage_bucket_iam_member.db_dump_creates.member == "serviceAccount:ge-dev-db-dump@test.iam.gserviceaccount.com"
    )
    error_message = "The dump account may create objects in the bucket and nothing else: no read, overwrite or delete."
  }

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
    error_message = "The dump account connects through the connector with IAM login, and holds no other project role."
  }
}

run "no_job_runs_until_an_image_is_named" {
  command = plan

  assert {
    condition = (
      length(google_cloud_run_v2_job.db_dump) == 0
      && length(google_cloud_scheduler_job.db_dump) == 0
      && length(google_monitoring_alert_policy.db_dump) == 0
    )
    error_message = "Without db_dump_image there is no job, schedule or alert."
  }
}

run "an_image_must_be_pinned_by_digest" {
  command = plan

  variables {
    db_dump_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/db-dump:latest"
  }

  expect_failures = [var.db_dump_image]
}

run "a_job_without_an_alert_address_is_refused" {
  command = plan

  variables {
    db_dump_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/db-dump@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }

  expect_failures = [var.db_dump_image]
}

run "the_job_runs_nightly_as_the_dump_account_and_alerts" {
  command = plan

  variables {
    db_dump_image = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/db-dump@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    alert_email   = "ops@example.com"
  }

  assert {
    condition = (
      google_cloud_run_v2_job.db_dump["ge-dev-db-dump"].template[0].template[0].service_account == "ge-dev-db-dump@test.iam.gserviceaccount.com"
      && google_cloud_run_v2_job.db_dump["ge-dev-db-dump"].template[0].template[0].containers[0].image == var.db_dump_image
    )
    error_message = "The job runs the pinned image as the dump account."
  }

  assert {
    condition = {
      for env in google_cloud_run_v2_job.db_dump["ge-dev-db-dump"].template[0].template[0].containers[0].env :
      env.name => env.value
      } == {
      GE_DB_DUMP_INSTANCE = "general-envs-poc-20260824:us-east1:ge-dev-pg"
      GE_DB_DUMP_USER     = "ge-dev-db-dump@test.iam"
      GE_DB_DUMP_DATABASE = "ge"
      GE_DB_DUMP_BUCKET   = "general-envs-poc-20260824-db-dumps"
    }
    error_message = "The job dumps ge on ge-dev-pg as its own IAM user into the dump bucket."
  }

  override_resource {
    target          = module.ge_database.google_sql_database_instance.this
    override_during = plan
    values = {
      name            = "ge-dev-pg"
      connection_name = "general-envs-poc-20260824:us-east1:ge-dev-pg"
    }
  }

  assert {
    condition = (
      google_cloud_scheduler_job.db_dump["ge-dev-db-dump"].schedule == "30 5 * * *"
      && google_cloud_scheduler_job.db_dump["ge-dev-db-dump"].time_zone == "Etc/UTC"
      && endswith(google_cloud_scheduler_job.db_dump["ge-dev-db-dump"].http_target[0].uri, "/jobs/ge-dev-db-dump:run")
      && google_cloud_scheduler_job.db_dump["ge-dev-db-dump"].http_target[0].oauth_token[0].service_account_email == "ge-dev-db-dump-schedule@test.iam.gserviceaccount.com"
      && google_cloud_run_v2_job_iam_member.db_dump_schedule_runs["ge-dev-db-dump"].member == "serviceAccount:ge-dev-db-dump-schedule@test.iam.gserviceaccount.com"
      && google_cloud_run_v2_job_iam_member.db_dump_schedule_runs["ge-dev-db-dump"].role == "roles/run.invoker"
    )
    error_message = "Scheduler starts the job at 05:30 UTC as its own account, which may only run that job."
  }

  assert {
    condition = (
      toset(keys(google_monitoring_alert_policy.db_dump)) == toset(["failed", "stale"])
      && alltrue([
        for policy in google_monitoring_alert_policy.db_dump :
        length(policy.notification_channels) == 1
      ])
      && strcontains(google_monitoring_alert_policy.db_dump["stale"].conditions[0].condition_prometheus_query_language[0].query, "[2h]")
    )
    error_message = "A failed night and 26 hours without a success both email the one alert channel."
  }

  # A never-seen series is absent from the start, so the hold, not the lookback,
  # must carry the missed-run window: a new job gets 24 hours before a stale alert.
  assert {
    condition = (
      google_monitoring_alert_policy.db_dump["stale"].conditions[0].condition_prometheus_query_language[0].duration == "86400s"
      && strcontains(google_monitoring_alert_policy.db_dump["stale"].conditions[0].condition_prometheus_query_language[0].query, "[2h]")
    )
    error_message = "The stale alert holds 24 hours over a 2-hour lookback, so a fresh job is not stale after one hour."
  }
}

run "the_job_apis_are_rows_in_the_one_registry" {
  command = plan

  assert {
    condition = alltrue([
      for api in ["run.googleapis.com", "cloudscheduler.googleapis.com", "storage.googleapis.com"] :
      google_project_service.required[api].service == api
    ])
    error_message = "Cloud Run, Cloud Scheduler and Cloud Storage are rows in local.required_apis."
  }
}
