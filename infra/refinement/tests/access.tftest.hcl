mock_provider "google" {}

override_data {
  target = data.google_project.this
  values = { number = "123" }
}

override_resource {
  target          = google_service_account.this["service"]
  override_during = plan
  values = {
    email = "ge-refinement@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-refinement@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.this["job"]
  override_during = plan
  values = {
    email = "ge-refinement-job@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-refinement-job@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.this["deployer"]
  override_during = plan
  values = {
    email = "ge-refinement-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-refinement-deployer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.this["push"]
  override_during = plan
  values = {
    email = "ge-refinement-push@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-refinement-push@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.this["signer"]
  override_during = plan
  values = {
    email = "ge-refinement-pack-signer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-refinement-pack-signer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_project_iam_custom_role.sign_pack_uploads
  override_during = plan
  values          = { id = "projects/test/roles/geRefinementSignPackUploads" }
}

override_resource {
  target          = google_project_iam_custom_role.stage_pack_uploads
  override_during = plan
  values          = { id = "projects/test/roles/geRefinementStagePackUploads" }
}

override_resource {
  target          = google_cloud_run_v2_service.refinement
  override_during = plan
  values          = { uri = "https://service.test" }
}

override_resource {
  target          = google_project_iam_custom_role.objects
  override_during = plan
  values          = { id = "projects/test/roles/geRefinementObjects" }
}

override_resource {
  target          = google_iam_workload_identity_pool.deploy
  override_during = plan
  values          = { name = "projects/123/locations/global/workloadIdentityPools/ge-refinement-deploy" }
}

override_resource {
  target          = google_iam_workload_identity_pool_provider.deploy
  override_during = plan
  values          = { name = "projects/123/locations/global/workloadIdentityPools/ge-refinement-deploy/providers/github" }
}

override_resource {
  target          = google_pubsub_topic.job_events
  override_during = plan
  values          = { id = "projects/test/topics/ge-refinement-job-events" }
}

# Every expected account and role is written out, so a grant added or lost in the .tf files fails here.
run "the_service_has_exactly_four_callers" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_service_iam_binding.callers.role == "roles/run.invoker"
      && google_cloud_run_v2_service_iam_binding.callers.name == "ge-refinement"
      && google_cloud_run_v2_service_iam_binding.callers.members == toset([
        "serviceAccount:ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com",
        "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com",
        "serviceAccount:ge-refinement-push@test.iam.gserviceaccount.com",
        "serviceAccount:ge-refinement-job@test.iam.gserviceaccount.com",
      ])
    )
    error_message = "Only the app's API, its worker, the push account and the jobs may call the service; no unsigned call."
  }

  assert {
    condition     = google_cloud_run_v2_service.refinement.template[0].service_account == "ge-refinement@test.iam.gserviceaccount.com"
    error_message = "The service runs as its own account, never as the project's default one."
  }
}

run "the_service_ignores_release_managed_fields" {
  command = plan

  assert {
    condition = toset([
      for token in split(
        ",",
        regex(
          "(?s)lifecycle\\s*\\{[^}]*?ignore_changes\\s*=\\s*\\[([^\\]]+)\\]",
          replace(
            regex(
              "(?ms)^resource \"google_cloud_run_v2_service\" \"refinement\" \\{.*?^\\}",
              file("${path.module}/main.tf"),
            ),
            "/(#|//)[^\\n]*/",
            "",
          ),
        )[0],
      ) : trimspace(token) if trimspace(token) != ""
      ]) == toset([
      "template",
      "traffic",
      "scaling",
      "client",
      "client_version",
      "launch_stage",
    ])
    error_message = "The private repository owns the service's template, traffic, scaling and deploy metadata, so Terraform must ignore them."
  }
}

run "the_updates_job_signs_in_as_the_service" {
  command = plan

  assert {
    condition = (
      google_cloud_run_v2_job.updates.name == "ge-refinement-updates"
      && google_cloud_run_v2_job.updates.location == "us-east1"
      && google_cloud_run_v2_job.updates.template[0].template[0].service_account == "ge-refinement@test.iam.gserviceaccount.com"
    )
    error_message = "Only the service's account can sign in to the database, so the job runs as it and never as the project's default one."
  }
}

run "the_service_signs_as_the_pack_upload_account" {
  command = plan

  assert {
    condition = (
      google_service_account.this["signer"].account_id == "ge-refinement-pack-signer"
      && output.deploy.pack_upload_signer == "ge-refinement-pack-signer@test.iam.gserviceaccount.com"
      && output.deploy.bucket == "general-envs-poc-20260824-refinement"
      && google_project_iam_custom_role.sign_pack_uploads.permissions == toset(["iam.serviceAccounts.signBlob"])
      && google_service_account_iam_binding.sign_pack_uploads.service_account_id == "projects/test/serviceAccounts/ge-refinement-pack-signer@test.iam.gserviceaccount.com"
      && google_service_account_iam_binding.sign_pack_uploads.role == "projects/test/roles/geRefinementSignPackUploads"
      && google_service_account_iam_binding.sign_pack_uploads.members == toset(["serviceAccount:ge-refinement@test.iam.gserviceaccount.com"])
    )
    error_message = "Grant the service signBlob on the upload signer and export that signer with the bucket."
  }
}

run "the_bucket_limits_the_signer_to_staging" {
  command = plan

  assert {
    condition     = keys(jsondecode(google_storage_bucket_iam_policy.files.policy_data)) == ["bindings"]
    error_message = "Keep only bindings in policy_data so the policy matches what the provider reads back."
  }

  assert {
    condition = (
      google_storage_bucket.files.name == "general-envs-poc-20260824-refinement"
      && google_storage_bucket.files.uniform_bucket_level_access
      && google_storage_bucket.files.public_access_prevention == "enforced"
      && !google_storage_bucket.files.force_destroy
      && google_storage_bucket_iam_policy.files.bucket == "general-envs-poc-20260824-refinement"
      && jsondecode(google_storage_bucket_iam_policy.files.policy_data).bindings == [
        {
          role    = "roles/storage.legacyBucketOwner"
          members = ["projectOwner:general-envs-poc-20260824"]
        },
        {
          role    = "projects/test/roles/geRefinementObjects"
          members = ["serviceAccount:ge-refinement@test.iam.gserviceaccount.com"]
        },
        {
          role    = "projects/test/roles/geRefinementStagePackUploads"
          members = ["serviceAccount:ge-refinement-pack-signer@test.iam.gserviceaccount.com"]
          condition = {
            title      = "State Pack staging only"
            expression = "resource.name.startsWith('projects/_/buckets/general-envs-poc-20260824-refinement/objects/state-pack-uploads/')"
          }
        },
      ]
    )
    error_message = "Keep the owner and service bindings and grant the signer access only under the staging prefix."
  }

  assert {
    condition     = google_project_iam_custom_role.stage_pack_uploads.permissions == toset(["storage.objects.create"])
    error_message = "The signer can create staged files without reading, listing or deleting them."
  }

  assert {
    condition = google_project_iam_custom_role.objects.permissions == toset([
      "storage.objects.create", "storage.objects.get", "storage.objects.list", "storage.objects.delete",
    ])
    error_message = "The service creates, reads, lists and deletes files and never manages the bucket."
  }
}

run "staging_excludes_similar_names_and_saved_files" {
  command = plan

  variables {
    project_id = "other-project"
  }

  assert {
    condition = (
      jsondecode(google_storage_bucket_iam_policy.files.policy_data).bindings[2].condition.expression
      == "resource.name.startsWith('projects/_/buckets/other-project-refinement/objects/state-pack-uploads/')"
      && one(google_storage_bucket.files.lifecycle_rule[0].condition).matches_prefix == tolist(["state-pack-uploads/"])
    )
    error_message = "Signing and deletion must agree on the exact top-level staging folder in each project's bucket."
  }

  assert {
    condition = alltrue([for path, staged in {
      "state-pack-uploads/role/upload/digest" = true
      "state-pack-uploads-old/file"           = false
      "state-pack-uploads"                    = false
      "role/state-pack-uploads/file"          = false
      "role/state-packs/blob"                 = false
    } : startswith(path, one(google_storage_bucket.files.lifecycle_rule[0].condition).matches_prefix[0]) == staged])
    error_message = "The planned deletion prefix must exclude similar names, nested folders and saved packs."
  }
}

run "only_hub_puts_use_the_upload_headers" {
  command = plan

  assert {
    condition = (
      length(google_storage_bucket.files.cors) == 1
      && google_storage_bucket.files.cors[0].origin == tolist(["https://dev.standardenvs.com"])
      && google_storage_bucket.files.cors[0].method == tolist(["PUT"])
      && google_storage_bucket.files.cors[0].response_header == tolist(["Content-Type", "x-goog-content-length-range", "x-goog-if-generation-match"])
    )
    error_message = "Allow the Hub's PUT with the three signed headers."
  }
}

run "configured_hub_origins_replace_the_default" {
  command = plan

  variables {
    hub_origins = ["https://app.example.test", "https://hub.example.test:8443"]
  }

  assert {
    condition     = toset(one(google_storage_bucket.files.cors).origin) == toset(["https://app.example.test", "https://hub.example.test:8443"])
    error_message = "Use exactly the deployment's Hub origins."
  }
}

run "a_wildcard_cannot_join_the_hub_origins" {
  command = plan

  variables {
    hub_origins = ["https://app.example.test", "*"]
  }

  expect_failures = [var.hub_origins]
}

run "only_staged_pack_uploads_expire_after_one_day" {
  command = plan

  assert {
    condition = (
      length(google_storage_bucket.files.lifecycle_rule) == 1
      && alltrue([for rule in google_storage_bucket.files.lifecycle_rule :
        one(rule.action).type == "Delete"
        && one(rule.condition).age == 1
        && one(rule.condition).matches_prefix == tolist(["state-pack-uploads/"])
      ])
    )
    error_message = "Only state-pack-uploads/ may expire in the refinement bucket."
  }
}

run "a_deleted_file_is_gone" {
  command = plan

  assert {
    condition     = google_storage_bucket.files.soft_delete_policy[0].retention_duration_seconds == 0
    error_message = "Deleting a person's files removes them: Google keeps no copy for its default 7 days."
  }
}

run "each_account_holds_only_its_own_project_roles" {
  command = plan

  assert {
    condition = (
      toset([for grant in google_project_iam_member.roles : "${grant.member} ${grant.role}"]) == toset([
        "serviceAccount:ge-refinement@test.iam.gserviceaccount.com roles/batch.jobsEditor",
        "serviceAccount:ge-refinement@test.iam.gserviceaccount.com roles/cloudsql.client",
        "serviceAccount:ge-refinement@test.iam.gserviceaccount.com roles/cloudsql.instanceUser",
        "serviceAccount:ge-refinement-job@test.iam.gserviceaccount.com roles/batch.agentReporter",
        "serviceAccount:ge-refinement-job@test.iam.gserviceaccount.com roles/logging.logWriter",
      ])
    )
    error_message = "A project role reaches every resource of its kind: no storage, secret, image or IAM role here, and nothing of Cloud SQL for a job."
  }

  assert {
    condition = (
      google_project_iam_member.job_reaches_the_database_server.role == "roles/cloudsql.client"
      && google_project_iam_member.job_reaches_the_database_server.member == "serviceAccount:ge-refinement-job@test.iam.gserviceaccount.com"
      && google_project_iam_member.job_reaches_the_database_server.condition[0].expression == "resource.name == \"projects/general-envs-poc-20260824/instances/ge-dev-pg\" && resource.service == \"sqladmin.googleapis.com\""
    )
    error_message = "A job's account may open the way to the server that holds the service's database and to no other."
  }

  assert {
    condition = (
      google_service_account_iam_member.service_starts_jobs_as.service_account_id == "projects/test/serviceAccounts/ge-refinement-job@test.iam.gserviceaccount.com"
      && google_service_account_iam_member.service_starts_jobs_as.role == "roles/iam.serviceAccountUser"
      && google_service_account_iam_member.service_starts_jobs_as.member == "serviceAccount:ge-refinement@test.iam.gserviceaccount.com"
    )
    error_message = "The service starts jobs as the job account and no other."
  }
}

run "only_the_service_reads_what_job_passwords_are_made_from" {
  command = plan

  assert {
    condition = (
      google_secret_manager_secret_iam_binding.job_keys.secret_id == "ge-refinement-job-keys"
      && google_secret_manager_secret_iam_binding.job_keys.role == "roles/secretmanager.secretAccessor"
      && google_secret_manager_secret_iam_binding.job_keys.members == toset(["serviceAccount:ge-refinement@test.iam.gserviceaccount.com"])
      && output.deploy.job_keys_secret == "ge-refinement-job-keys"
    )
    error_message = "A job that read this secret could work out every other job's password."
  }
}

run "the_release_gets_the_names_the_service_checks_and_starts_jobs_with" {
  command = plan

  assert {
    condition = (
      output.deploy.push_account == google_pubsub_subscription.service.push_config[0].oidc_token[0].service_account_email
      && output.deploy.push_account == "ge-refinement-push@test.iam.gserviceaccount.com"
    )
    error_message = "The service takes job events from this account only, so it must be the one that sends them."
  }

  assert {
    condition = (
      output.deploy.job_network == "projects/general-envs-poc-20260824/global/networks/ge-batch-vpc"
      && output.deploy.job_subnet == "projects/general-envs-poc-20260824/regions/us-east1/subnetworks/ge-batch-subnet"
    )
    error_message = "A job's machine runs on the Batch network, whose us-east1 subnet has no region in its name."
  }
}

run "only_the_job_reads_images_and_only_the_deployer_writes_them" {
  command = plan

  assert {
    condition = (
      { for role, grant in google_artifact_registry_repository_iam_binding.images : role => grant.members } == {
        "roles/artifactregistry.reader" = toset(["serviceAccount:ge-refinement-job@test.iam.gserviceaccount.com"])
        "roles/artifactregistry.writer" = toset(["serviceAccount:ge-refinement-deployer@test.iam.gserviceaccount.com"])
      }
      && alltrue([for grant in google_artifact_registry_repository_iam_binding.images : grant.repository == "ge-refinement"])
    )
    error_message = "The images hold private code."
  }
}

run "job_events_come_from_batch_and_reach_the_service_signed" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      google_pubsub_topic_iam_binding.batch_publishes.topic == "ge-refinement-job-events"
      && google_pubsub_topic_iam_binding.batch_publishes.role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_binding.batch_publishes.members == toset(["serviceAccount:service-123@gcp-sa-cloudbatch.iam.gserviceaccount.com"])
    )
    error_message = "Only Batch's service agent publishes; a job's own account must not (TB14)."
  }

  assert {
    condition = (
      google_pubsub_subscription.service.push_config[0].push_endpoint == "https://service.test/events/jobs"
      && google_pubsub_subscription.service.push_config[0].oidc_token[0].service_account_email == "ge-refinement-push@test.iam.gserviceaccount.com"
      && google_pubsub_subscription.service.push_config[0].oidc_token[0].audience == "https://service.test"
    )
    error_message = "Each push carries the push account's token, made for this service."
  }

  assert {
    condition = (
      toset([for sub in google_pubsub_subscription.app : sub.name]) == toset(["ge-refinement-job-events-prod", "ge-refinement-job-events-staging"])
      && toset([for grant in google_pubsub_subscription_iam_member.worker_consumes : "${grant.subscription} ${grant.role} ${grant.member}"]) == toset([
        "ge-refinement-job-events-prod roles/pubsub.subscriber serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com",
        "ge-refinement-job-events-staging roles/pubsub.subscriber serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com",
      ])
      && alltrue([for sub in concat([google_pubsub_subscription.service], values(google_pubsub_subscription.app)) : sub.expiration_policy[0].ttl == ""])
    )
    error_message = "Each deployment's worker pulls its own copy, and no subscription expires while idle."
  }
}

run "the_deployer_is_one_workflow_of_one_repository" {
  command = plan

  assert {
    condition = nonsensitive(google_iam_workload_identity_pool_provider.deploy.attribute_condition) == join(" && ", [
      "assertion.repository == 'example-org/private-service'",
      "assertion.repository_id == '424242'",
      "assertion.repository_owner_id == '368983307'",
      "assertion.ref == 'refs/heads/main'",
      "assertion.workflow_ref == 'example-org/private-service/.github/workflows/deploy.yml@refs/heads/main'",
    ])
    error_message = "Nothing but deploy.yml on that repository's main may become the deployer."
  }

  assert {
    condition = (
      toset([for grant in [
        google_cloud_run_v2_service_iam_member.deployer_releases,
        google_service_account_iam_member.deployer_acts_as_service,
        ] : "${grant.role} ${grant.member}"]) == toset([
        "roles/run.developer serviceAccount:ge-refinement-deployer@test.iam.gserviceaccount.com",
        "roles/iam.serviceAccountUser serviceAccount:ge-refinement-deployer@test.iam.gserviceaccount.com",
      ])
      && google_service_account_iam_member.deployer_acts_as_service.service_account_id == "projects/test/serviceAccounts/ge-refinement@test.iam.gserviceaccount.com"
    )
    error_message = "The deployer updates this service and acts as its account, not as the job's."
  }

  assert {
    condition = (
      google_cloud_run_v2_job_iam_member.deployer_runs_updates.name == "ge-refinement-updates"
      && google_cloud_run_v2_job_iam_member.deployer_runs_updates.location == "us-east1"
      && google_cloud_run_v2_job_iam_member.deployer_runs_updates.role == "roles/run.developer"
      && google_cloud_run_v2_job_iam_member.deployer_runs_updates.member == "serviceAccount:ge-refinement-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "A release changes and runs the updates job, and no other job of the project."
  }

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.deployer_reads_app_images.repository == "ge"
      && google_artifact_registry_repository_iam_member.deployer_reads_app_images.location == "us-east1"
      && google_artifact_registry_repository_iam_member.deployer_reads_app_images.role == "roles/artifactregistry.reader"
      && google_artifact_registry_repository_iam_member.deployer_reads_app_images.member == "serviceAccount:ge-refinement-deployer@test.iam.gserviceaccount.com"
    )
    error_message = "The deployer reads the app's images and never writes them."
  }
}

# Deploy's log is public and apply prints each resource's id, which holds an IAM grant's member.
run "no_grant_or_output_names_the_private_repository" {
  command = plan

  assert {
    condition     = google_service_account_iam_member.github_deploys.member == "principalSet://iam.googleapis.com/projects/123/locations/global/workloadIdentityPools/ge-refinement-deploy/*"
    error_message = "The grant names the pool, whose one provider admits only that repository."
  }

  assert {
    condition     = !can(regex("424242|private-service", jsonencode(output.deploy)))
    error_message = "Outputs are printed."
  }

  assert {
    condition = (
      output.deploy.updates_job == "ge-refinement-updates"
      && output.deploy.database_instance == "general-envs-poc-20260824:us-east1:ge-dev-pg"
    )
    error_message = "The release finds the updates job, and the database's proxy the instance, by these names."
  }
}

run "the_service_signs_in_to_its_database_as_itself" {
  command = plan

  assert {
    condition = (
      google_sql_database.refinement.name == "refinement"
      && google_sql_database.refinement.instance == "ge-dev-pg"
      && google_sql_user.service.name == "ge-refinement@test.iam"
      && google_sql_user.service.type == "CLOUD_IAM_SERVICE_ACCOUNT"
      && google_sql_user.service.instance == "ge-dev-pg"
      && length(coalesce(google_sql_user.service.database_roles, [])) == 0
    )
    error_message = "The service signs in as itself, with no password and no Postgres role."
  }
}

run "an_unset_secret_stops_the_plan" {
  command = plan

  variables {
    refinement_repository    = ""
    refinement_repository_id = ""
  }

  expect_failures = [var.refinement_repository, var.refinement_repository_id]
}

# The id goes between quotes in the provider's condition, so one with a quote could admit every repository.
run "an_owner_id_that_is_not_a_number_stops_the_plan" {
  command = plan

  variables {
    github_repository_owner_id = "1' || assertion.repository != '"
  }

  expect_failures = [var.github_repository_owner_id]
}

# The name ends up in a subscription's name.
run "a_deployment_name_with_a_space_stops_the_plan" {
  command = plan

  variables {
    event_deployments = ["prod eu"]
  }

  expect_failures = [var.event_deployments]
}
