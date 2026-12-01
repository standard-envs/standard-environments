mock_provider "google" {
  mock_resource "google_service_account" {
    defaults = {
      name = "projects/ge-security-test/serviceAccounts/mock-control@ge-security-test.iam.gserviceaccount.com"
    }
  }
}
mock_provider "random" {}

variables {
  project_id               = "ge-security-test"
  openrouter_api_key       = "synthetic-test-only"
  cheaperinference_api_key = "synthetic-ci-test-only"
  catalog_sync_image       = "example.invalid/catalog-sync@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  runtime_proxy_image      = "us-east1-docker.pkg.dev/ge-security-test/ge/gateway-runtime@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
  management_invoker_members = [
    "serviceAccount:ge-worker@ge-security-test.iam.gserviceaccount.com",
  ]
  control_plane_impersonator_members = [
    "user:operator@example.com",
  ]
  call_record_subscriber_members = [
    "serviceAccount:ge-worker@ge-security-test.iam.gserviceaccount.com",
  ]
}

run "runtime_facade_is_public_and_management_origin_is_private" {
  command = apply

  assert {
    condition = (
      google_cloud_run_v2_service_iam_member.runtime_public.member == "allUsers" &&
      google_cloud_run_v2_service.runtime_proxy.invoker_iam_disabled &&
      length(google_cloud_run_v2_service_iam_member.public) == 0 &&
      google_cloud_run_v2_service_iam_member.runtime_public.name == google_cloud_run_v2_service.runtime_proxy.name &&
      google_cloud_run_v2_service_iam_member.runtime_invokes_gateway.name == google_cloud_run_v2_service.gateway.name &&
      google_cloud_run_v2_service_iam_member.runtime_invokes_gateway.member == "serviceAccount:${google_service_account.runtime_proxy.email}" &&
      google_cloud_run_v2_service_iam_member.catalog_invokes_gateway.member == "serviceAccount:${google_service_account.catalog_sync.email}" &&
      google_cloud_run_v2_service_iam_member.control_plane_invokes_gateway.member == "serviceAccount:${google_service_account.control_plane.email}" &&
      alltrue([
        for grant in google_cloud_run_v2_service_iam_member.management_invoker :
        grant.member != "allUsers" && grant.name == google_cloud_run_v2_service.gateway.name
      ])
    )
    error_message = "Only the inference facade may be public; management requires named identities."
  }


  assert {
    condition = alltrue([
      for grant in google_service_account_iam_member.control_plane_impersonator :
      grant.service_account_id == google_service_account.control_plane.name &&
      grant.role == "roles/iam.serviceAccountTokenCreator" &&
      grant.member != "allUsers"
    ]) && google_service_account.control_plane.account_id == "ge-litellm-poc-control"
    error_message = "Only named operators may mint tokens as the management client."
  }

  assert {
    condition = (
      google_cloud_run_v2_service.runtime_proxy.template[0].service_account == google_service_account.runtime_proxy.email &&
      length(google_cloud_run_v2_service.runtime_proxy.template[0].volumes) == 0 &&
      length(google_cloud_run_v2_service.runtime_proxy.template[0].containers[0].volume_mounts) == 0 &&
      length(google_cloud_run_v2_service.runtime_proxy.template[0].containers[0].env) == 2 &&
      alltrue([
        for env in google_cloud_run_v2_service.runtime_proxy.template[0].containers[0].env :
        length(env.value_source) == 0 && env.value == google_cloud_run_v2_service.gateway.uri
      ])
    )
    error_message = "The public facade must have no secrets or database volumes and may know only its upstream origin."
  }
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
    condition = one([
      for env in google_cloud_run_v2_job.catalog_sync.template[0].template[0].containers[0].env :
      env.value if env.name == "GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE"
    ]) == google_cloud_run_v2_service.gateway.uri
    error_message = "Catalog sync must send an audience-bound Cloud Run identity token."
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

  assert {
    condition = (
      google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].timeout == "1800s" &&
      google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].service_account == google_service_account.catalog_sync.email &&
      google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].image == var.catalog_sync_image &&
      join(" ", google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].command) == "python -m ge_core.adapters.provider_sync_cli" &&
      one([
        for env in google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].env :
        env.value if env.name == "GE_PROVIDER_SYNC_ID"
      ]) == "openrouter" &&
      alltrue([
        for env in google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].env :
        env.name != "OPENROUTER_API_KEY"
      ]) &&
      one([
        for env in google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].env :
        env.value if env.name == "GE_METER__LITELLM_BASE_URL"
      ]) == google_cloud_run_v2_service.gateway.uri &&
      one([
        for env in google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].env :
        env.value if env.name == "GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE"
      ]) == google_cloud_run_v2_service.gateway.uri &&
      one([
        for env in google_cloud_run_v2_job.openrouter_catalog_sync.template[0].template[0].containers[0].env :
        env.value_source[0].secret_key_ref[0].secret if env.name == "GE_METER__LITELLM_MASTER_KEY"
      ]) == google_secret_manager_secret.gateway["master-key"].secret_id
    )
    error_message = "OpenRouter catalog sync must use the shared image, provider_sync_cli, and the gateway master key."
  }
}

run "gateway_database_has_backups_and_point_in_time_recovery" {
  command = plan

  assert {
    condition = (
      google_sql_database_instance.litellm.settings[0].backup_configuration[0].enabled &&
      google_sql_database_instance.litellm.settings[0].backup_configuration[0].point_in_time_recovery_enabled
    )
    error_message = "The gateway database holds users' saved keys for gateway keys and must be recoverable."
  }
}

run "public_domain_is_mapped_only_when_named_and_only_to_the_facade" {
  command = plan

  variables {
    runtime_public_domain = "gateway.example.com"
  }

  assert {
    condition = (
      one(google_cloud_run_domain_mapping.runtime_proxy[*].name) == "gateway.example.com" &&
      one(google_cloud_run_domain_mapping.runtime_proxy[*].spec[0].route_name) == google_cloud_run_v2_service.runtime_proxy.name
    )
    error_message = "The public name must point at the inference facade, never the management origin."
  }
}

run "no_public_domain_when_none_is_named" {
  command = plan

  variables {
    runtime_public_domain = ""
  }

  assert {
    condition     = length(google_cloud_run_domain_mapping.runtime_proxy) == 0
    error_message = "An empty domain must map nothing."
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

  assert {
    condition = (
      [for volume in google_cloud_run_v2_service.gateway.template[0].volumes : volume.name] == ["config", "callbacks", "cloudsql"] &&
      [for mount in google_cloud_run_v2_service.gateway.template[0].containers[0].volume_mounts : mount.name] == ["config", "callbacks", "cloudsql"]
    )
    error_message = "Gateway volumes and mounts must stay in Cloud Run's returned order (config, callbacks, cloudsql), or every plan shows them swapping."
  }
}

run "config_updates_roll_the_gateway_revision" {
  command = apply

  assert {
    condition = one([
      for volume in google_cloud_run_v2_service.gateway.template[0].volumes :
      one([for item in volume.secret[0].items : item.version if item.path == "config.yaml"])
      if volume.name == "config"
      ]) == google_secret_manager_secret_version.config.version && one([
      for volume in google_cloud_run_v2_service.gateway.template[0].volumes :
      one([for item in volume.secret[0].items : item.version if item.path == "strip_provider_headers.py"])
      if volume.name == "config"
      ]) == google_secret_manager_secret_version.header_filter.version && one([
      for volume in google_cloud_run_v2_service.gateway.template[0].volumes :
      one([for item in volume.secret[0].items : item.version if item.path == "ge_callbacks.py"])
      if volume.name == "callbacks"
      ]) == google_secret_manager_secret_version.callbacks.version && one([
      for volume in google_cloud_run_v2_service.gateway.template[0].volumes :
      one([for item in volume.secret[0].items : item.version if item.path == "ge_call_records.py"])
      if volume.name == "callbacks"
      ]) == google_secret_manager_secret_version.call_records.version && one([
      for volume in google_cloud_run_v2_service.gateway.template[0].volumes :
      one([for item in volume.secret[0].items : item.version if item.path == "ge_cache_rules.json"])
      if volume.name == "callbacks"
      ]) == google_secret_manager_secret_version.cache_rules.version && one([
      for mount in google_cloud_run_v2_service.gateway.template[0].containers[0].volume_mounts :
      mount.mount_path if mount.name == "callbacks"
      ]) == "/callbacks" && one([
      for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env :
      env.value if env.name == "PYTHONPATH"
    ]) == "/callbacks" && google_secret_manager_secret_iam_member.gateway_reads["callbacks"].role == "roles/secretmanager.secretAccessor"
    error_message = "The gateway revision must pin its config, header filter and callbacks, mount the callback module, and put it on PYTHONPATH."
  }
}

run "only_the_runtime_proxy_scales_to_zero" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_service.runtime_proxy.template[0].scaling[0].min_instance_count == 0
    error_message = "The runtime proxy stops when idle; the worker wakes it at launch."
  }

  assert {
    condition     = google_cloud_run_v2_service.gateway.template[0].scaling[0].min_instance_count == 1
    error_message = "LiteLLM starts in about 60 s, past the worker's 10 s control calls, so it stays warm."
  }
}

# This checks only the configured flag: Terraform cannot start LiteLLM, so the
# post-apply ConnectTimeout log count in runbook section 5 proves the jobs run.
run "the_gateway_keeps_its_cpu_between_requests" {
  command = plan

  assert {
    condition     = google_cloud_run_v2_service.gateway.template[0].containers[0].resources[0].cpu_idle == false
    error_message = "LiteLLM's scheduled jobs and call-record writes run between requests, so the gateway keeps its CPU (instance-based billing)."
  }
}

run "call_records_bucket_is_private_and_the_gateway_only_adds_to_it" {
  command = apply

  assert {
    condition = (
      google_storage_bucket.call_records.uniform_bucket_level_access &&
      google_storage_bucket.call_records.public_access_prevention == "enforced" &&
      length(google_storage_bucket.call_records.lifecycle_rule) == 0 &&
      !google_storage_bucket.call_records.force_destroy
    )
    error_message = "The call-records bucket must be private, keep records with no lifecycle rule, and refuse a forced destroy."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.gateway_creates_call_records.role == "roles/storage.objectCreator" &&
      one([
        for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env :
        env.value if env.name == "GE_CALL_RECORDS_BUCKET"
      ]) == google_storage_bucket.call_records.name
    )
    error_message = "The gateway must be told the bucket and may only create objects in it."
  }

  assert {
    condition = (
      google_storage_notification.call_records.object_name_prefix == "users/" &&
      google_storage_notification.call_records.event_types == toset(["OBJECT_FINALIZE"]) &&
      keys(google_pubsub_subscription.call_records) == ["prod"] &&
      [for m in google_pubsub_subscription_iam_member.worker_consumes_call_records : m.role] == ["roles/pubsub.subscriber"]
    )
    error_message = "Each deployment's worker pulls its own subscription to the records' finalize notices, and only pulls."
  }

  assert {
    condition = (
      google_project_iam_custom_role.call_record_deletion.permissions == toset([
        "storage.objects.list", "storage.objects.get", "storage.objects.delete"
      ]) &&
      alltrue([for member in var.call_record_subscriber_members :
        google_storage_bucket_iam_member.worker_deletes_call_records[member].bucket == google_storage_bucket.call_records.name &&
        google_storage_bucket_iam_member.worker_deletes_call_records[member].member == member &&
        google_storage_bucket_iam_member.worker_deletes_call_records[member].role == google_project_iam_custom_role.call_record_deletion.id
      ])
    )
    error_message = "Only configured workers may list, read metadata and delete call-record objects, with the grant on this bucket."
  }
}
