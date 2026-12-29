mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

# These runs pin exact grantees, so the committed developers roster stays out of them.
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
  target          = module.ge_database.google_service_account.runtime
  override_during = plan
  values = {
    email = "ge-dev-runtime@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-runtime@test.iam.gserviceaccount.com"
  }
}

# A known reserved address at plan, so a test can say the VM egresses from it.
override_resource {
  target          = google_compute_address.main_vm_egress
  override_during = plan
  values          = { address = "203.0.113.7" }
}

# A known plugin-run account at plan, so a test can say the VM is told it.
override_resource {
  target          = google_service_account.plugin_run
  override_during = plan
  values = {
    email = "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-plugin-run@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_secret_manager_secret.main_vm_env
  override_during = plan
  values          = { id = "projects/test/secrets/ge-main-env" }
}

override_resource {
  target          = google_secret_manager_secret.main_vm_tunnel_token
  override_during = plan
  values          = { id = "projects/test/secrets/ge-main-cloudflared-token" }
}

override_resource {
  target          = google_secret_manager_secret.temporal_client
  override_during = plan
  values          = { id = "projects/test/secrets/ge-dev-temporal-tls-client" }
}

override_resource {
  target          = google_secret_manager_secret.runner_trust
  override_during = plan
  values          = { id = "projects/test/secrets/runner-trust" }
}

run "main_vm_exists_only_while_its_switch_is_on" {
  command = plan

  # dev.auto.tfvars turns it on since the cutover (2026-09-29); the switch still decides.
  # Zero takes releases from this VM's bucket, so it goes off with it.
  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }

  assert {
    condition = toset(keys(google_secret_manager_secret.runner_trust)) == toset([
      "ge-main-runner-publication-public", "ge-main-runner-admission-private",
      "ge-runner-publication-private", "ge-runner-admission-public",
      ]) && alltrue([
      for name in keys(google_secret_manager_secret_iam_member.main_vm_reads) :
      !startswith(name, "runner-")
    ])
    error_message = "Disabling the VM must retain all runner secrets while revoking its trust reads."
  }

  assert {
    condition     = length(google_compute_instance.main_vm) == 0 && length(google_service_account.deployer) == 0
    error_message = "With main_vm_enabled off, a plan must not create the main VM or its deployer."
  }

  assert {
    condition     = toset(keys(google_storage_bucket_iam_member.cas_staging_delete)) == toset(["poc-storage"])
    error_message = "The laptop's storage account uploads whether or not the VM runs, so only its staging delete stays."
  }
}

run "main_vm_security_contract" {
  command = plan

  variables {
    main_vm_enabled = true
  }

  assert {
    condition     = google_project_iam_member.main_vm_quota["ge-dev-main"].role == "roles/serviceusage.serviceUsageConsumer" && google_project_iam_member.main_vm_quota["ge-dev-main"].member == "serviceAccount:${module.ge_database.runtime_service_account}"
    error_message = "The storage adapter bills calls to the project (quota_project_id), which needs serviceusage.services.use (cutover 2026-09-29)."
  }

  assert {
    condition = (
      toset([for binding in google_storage_bucket_iam_member.cas_staging_delete : binding.member]) == toset([
        "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com",
        "serviceAccount:ge-poc-storage@${var.project_id}.iam.gserviceaccount.com",
      ])
      && alltrue([
        for binding in google_storage_bucket_iam_member.cas_staging_delete :
        binding.role == "roles/storage.objectUser"
        && binding.bucket == "${var.project_id}-cas"
        && binding.condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/staging/\")"
      ])
    )
    error_message = "Uploads delete their staging copy, so both CAS accounts may delete under staging/ and nowhere else."
  }

  assert {
    condition = (
      length(google_compute_instance.main_vm["ge-dev-main"].network_interface[0].access_config) == 1
      && google_compute_instance.main_vm["ge-dev-main"].network_interface[0].access_config[0].nat_ip == "203.0.113.7"
      && google_compute_address.main_vm_egress["ge-dev-main"].address_type == "EXTERNAL"
      && output.main_vm_egress_ip == "203.0.113.7"
    )
    error_message = "The main VM egresses from one reserved address (ADR-0011, 2026-10-02); ingress stays IAP only."
  }

  assert {
    condition = alltrue([
      for allow in google_compute_firewall.app_iap_ssh.allow :
      allow.protocol == "tcp" && toset(allow.ports) == toset(["22"])
    ]) && google_compute_firewall.app_iap_ssh.source_ranges == toset(["35.235.240.0/20"])
    error_message = "The only ingress to the app VPC is SSH from Google's IAP range."
  }

  assert {
    condition     = google_compute_instance.main_vm["ge-dev-main"].service_account[0].email == "ge-dev-runtime@test.iam.gserviceaccount.com"
    error_message = "The VM runs as the GE runtime account, never the default compute account."
  }

  assert {
    condition     = google_compute_instance.main_vm["ge-dev-main"].machine_type == "e2-standard-2"
    error_message = "The main VM is the e2-standard-2 of KTD1."
  }

  assert {
    condition = (
      google_compute_instance.main_vm["ge-dev-main"].metadata["enable-oslogin"] == "TRUE"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["enable-guest-attributes"] == "TRUE"
      && !contains(keys(google_compute_instance.main_vm["ge-dev-main"].metadata), "ge-release")
    )
    error_message = "OS Login and guest attributes are on, and no release is set at create."
  }

  assert {
    condition = (
      google_compute_instance.main_vm["ge-dev-main"].metadata["ge-plugin-run-service-account"] == "ge-dev-plugin-run@test.iam.gserviceaccount.com"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-plugin-run-job"] == "ge-plugin-run"
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-plugin-run-region"] == "us-east1"
    )
    error_message = "The VM is told the plugin-run job's account, so no one copies it into the env secret."
  }

  assert {
    condition = alltrue([
      google_compute_instance.main_vm["ge-dev-main"].metadata["ge-compose"] == file("${path.module}/../../main-vm/compose.yaml"),
      google_compute_instance.main_vm["ge-dev-main"].metadata["ge-release-script"] == file("${path.module}/../../main-vm/ge-release.sh"),
      !strcontains(google_compute_instance.main_vm["ge-dev-main"].metadata["ge-compose"], "caddy"),
    ])
    error_message = "The VM receives its compose file and release watcher from this checkout, with no Caddy."
  }

  assert {
    condition     = google_compute_disk.main_vm_scratch["ge-dev-main"].size == 50
    error_message = "The VM's only extra disk is the 50 GiB scratch of caches; no root attachment snapshots it."
  }

  assert {
    condition = toset([
      for name, binding in google_secret_manager_secret_iam_member.main_vm_reads : name
      ]) == toset([
      "env-control-plane", "env-web", "tunnel", "temporal-ca",
      "temporal-main-api", "temporal-main-worker",
      "runner-ge-main-runner-publication-public", "runner-ge-main-runner-admission-private",
    ])
    error_message = "The runtime reads its env, tunnel, TLS and two runner halves, never the publication private key or signer admission public key."
  }

  assert {
    condition = toset(keys(google_secret_manager_secret.runner_trust)) == toset([
      "ge-main-runner-publication-public", "ge-main-runner-admission-private",
      "ge-runner-publication-private", "ge-runner-admission-public",
    ])
    error_message = "Both pairs have persistent Secret Manager containers; private versions stay outside Terraform state."
  }

  assert {
    condition = (
      google_service_account_iam_member.main_vm_acts_as_batch_worker["ge-dev-main"].role == "roles/iam.serviceAccountTokenCreator"
      && google_service_account_iam_member.main_vm_acts_as_batch_worker["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
      && endswith(google_service_account_iam_member.main_vm_acts_as_batch_worker["ge-dev-main"].service_account_id, "/serviceAccounts/ge-batch-worker@${var.project_id}.iam.gserviceaccount.com")
    )
    error_message = "The main VM submits Batch jobs as ge-batch-worker by impersonation, with no key (OQ4)."
  }


  assert {
    condition     = google_compute_instance.main_vm["ge-dev-main"].metadata["startup-script"] == file("${path.module}/../../main-vm/startup.sh")
    error_message = "The VM boots from this checkout's startup.sh, which writes the env files and Temporal pairs."
  }

  assert {
    condition     = module.temporal_server.client_firewall_ranges == ["10.123.0.0/24"]
    error_message = "The Temporal frontend admits the app subnet, on 7233 only."
  }
}

run "deployer_contract" {
  command = plan

  variables {
    main_vm_enabled = true
  }

  assert {
    condition = toset(google_project_iam_custom_role.deployer["ge-dev-main"].permissions) == toset([
      "compute.instances.get",
    ])
    error_message = "On the VM, the deployer only reads its metadata; it cannot set metadata, so it cannot touch startup-script."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.deployer_writes_release["ge-dev-main"].bucket == google_storage_bucket.main_vm_release["ge-dev-main"].name
      && google_storage_bucket_iam_member.deployer_writes_release["ge-dev-main"].role == "roles/storage.objectUser"
      && google_storage_bucket_iam_member.main_vm_reads_release["ge-dev-main"].role == "roles/storage.objectViewer"
      && google_storage_bucket_iam_member.main_vm_reads_release["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
    )
    error_message = "The deployer writes the release bucket and the VM only reads it, so the app's own identity cannot pick its release."
  }

  assert {
    condition = (
      google_storage_bucket.main_vm_release["ge-dev-main"].public_access_prevention == "enforced"
      && google_storage_bucket.main_vm_release["ge-dev-main"].uniform_bucket_level_access
      && google_compute_instance.main_vm["ge-dev-main"].metadata["ge-release-bucket"] == google_storage_bucket.main_vm_release["ge-dev-main"].name
    )
    error_message = "The release bucket is private, and startup.sh learns its name from Terraform's metadata."
  }

  assert {
    condition = alltrue([
      strcontains(google_iam_workload_identity_pool_provider.github_deploy["ge-dev-main"].attribute_condition, "assertion.ref == 'refs/heads/main'"),
      strcontains(google_iam_workload_identity_pool_provider.github_deploy["ge-dev-main"].attribute_condition, ":environment:production'"),
      strcontains(google_iam_workload_identity_pool_provider.github_deploy["ge-dev-main"].attribute_condition, "/.github/workflows/deploy.yml@refs/heads/main'"),
    ])
    error_message = "Only the Deploy workflow on main, in production, may act as the deployer."
  }

  assert {
    condition     = google_iam_workload_identity_pool.github_deploy["ge-dev-main"].workload_identity_pool_id != google_iam_workload_identity_pool.github_migrations.workload_identity_pool_id
    error_message = "The deploy provider has its own pool, so no deploy token can act as the migrator."
  }
}

run "every_api_is_enabled_through_the_one_registry" {
  command = plan

  assert {
    condition = alltrue([
      for api in ["cloudbilling.googleapis.com", "compute.googleapis.com", "secretmanager.googleapis.com", "monitoring.googleapis.com", "cloudkms.googleapis.com"] :
      google_project_service.required[api].service == api
    ])
    error_message = "The main VM's and the vault's APIs are rows in local.required_apis, not a second resource for the same service."
  }
}

run "running_out_of_memory_reaches_the_operator" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  assert {
    condition = (
      length(google_monitoring_alert_policy.cloud_sql_memory["ge-dev-main"].notification_channels) == 1
      && google_monitoring_notification_channel.alerts["primary"].labels.email_address == "ops@example.com"
      && strcontains(google_monitoring_alert_policy.cloud_sql_memory["ge-dev-main"].conditions[0].condition_threshold[0].filter, "metric.type = \"cloudsql.googleapis.com/database/memory/utilization\"")
      && google_monitoring_alert_policy.cloud_sql_memory["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.cloud_sql_memory["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 0.9
      && google_monitoring_alert_policy.cloud_sql_memory["ge-dev-main"].conditions[0].condition_threshold[0].duration == "600s"
    )
    error_message = "Memory above 90% for ten minutes emails the operator."
  }
}

run "a_pinned_database_cpu_reaches_the_operator" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  # The mock leaves a channel id unknown at plan, so give it one to compare against.
  override_resource {
    target          = google_monitoring_notification_channel.alerts
    override_during = plan
    values = {
      id = "projects/test/notificationChannels/ops"
    }
  }

  assert {
    condition = (
      google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].notification_channels == tolist([google_monitoring_notification_channel.alerts["primary"].id])
      && google_monitoring_notification_channel.alerts["primary"].labels.email_address == "ops@example.com"
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].filter == "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:ge-dev-pg\" AND metric.type = \"cloudsql.googleapis.com/database/cpu/utilization\""
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 0.9
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].duration == "900s"
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "60s"
      && google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_MEAN"
    )
    error_message = "CPU above 90% for fifteen minutes emails the operator."
  }
}

run "a_lock_pileup_reaches_the_operator" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  assert {
    condition = (
      google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 9
      && google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"].conditions[0].condition_threshold[0].duration == "600s"
      && strcontains(google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"].conditions[0].condition_threshold[0].filter, "metric.label.wait_event_type = \"Lock\"")
      && strcontains(google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"].conditions[0].condition_threshold[0].filter, "metric.label.backend_type = \"client backend\"")
    )
    error_message = "Ten client sessions waiting on locks for ten minutes alerts the operator."
  }
}

run "the_operator_can_release_by_hand" {
  command = plan

  variables {
    main_vm_enabled = true
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.operator_writes_release["ge-dev-main"].role == "roles/storage.objectUser"
      && google_storage_bucket_iam_member.operator_writes_release["ge-dev-main"].member == var.operator_impersonator_member
      && google_compute_instance_iam_member.operator_reads_release_report["ge-dev-main"].member == var.operator_impersonator_member
      && google_compute_instance_iam_member.operator_reads_release_report["ge-dev-main"].instance_name == "ge-dev-main"
    )
    error_message = "mise run main-vm:release runs as the operator, who needs the deployer's two rights and nothing more."
  }
}

run "vault_keeps_no_copy_of_a_revoked_secret" {
  command = plan

  assert {
    condition = (
      google_storage_bucket.vault.versioning[0].enabled == false
      && google_storage_bucket.vault.soft_delete_policy[0].retention_duration_seconds == 0
    )
    error_message = "Deleting a vault object removes it: no old generation, no soft-deleted copy."
  }
}

run "api_deletes_named_plugin_run_files" {
  command = plan
  variables {
    main_vm_enabled = true
  }
  override_resource {
    target          = google_project_iam_custom_role.plugin_run_api_cleanup
    override_during = plan
    values          = { id = "projects/test/roles/gePluginRunApiCleanup" }
  }
  assert {
    condition = (
      google_project_iam_custom_role.plugin_run_api_cleanup.permissions == toset(["storage.objects.delete"])
      && google_storage_bucket_iam_member.main_vm_plugin_run_cleanup["ge-dev-main"].role == google_project_iam_custom_role.plugin_run_api_cleanup.id
      && google_storage_bucket_iam_member.main_vm_plugin_run_cleanup["ge-dev-main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
      && google_storage_bucket_iam_member.main_vm_plugin_run_cleanup["ge-dev-main"].bucket == "${var.project_id}-cas"
      && google_storage_bucket_iam_member.main_vm_plugin_run_cleanup["ge-dev-main"].condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/plugin-runs/\")"
    )
    error_message = "The API runtime may delete only named plugin-run objects with this custom grant."
  }
}

run "every_production_alert_reaches_the_operator" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  assert {
    condition = alltrue([
      for policy in [
        google_monitoring_alert_policy.critical_lines["ge-dev-main"],
        google_monitoring_alert_policy.error_lines["ge-dev-main"],
        google_monitoring_alert_policy.job_failures["ge-dev-main"],
        google_monitoring_alert_policy.missed_events["ge-dev-main"],
        google_monitoring_alert_policy.undrained_passes["ge-dev-main"],
        google_monitoring_alert_policy.warning_flood["ge-dev-main"],
        google_monitoring_alert_policy.cloud_sql_lock_waits["ge-dev-main"],
        google_monitoring_alert_policy.cloud_sql_cpu["ge-dev-main"],
        google_monitoring_alert_policy.billing_failures["ge-dev-main"],
        google_monitoring_alert_policy.uptime["site"],
        google_monitoring_alert_policy.uptime["api"],
      ] : length(policy.notification_channels) == 1
    ])
    error_message = "Every production alert emails the alert channel."
  }

  assert {
    condition = alltrue([
      for reason in ["credential_configuration", "credential_unusable", "owner_inactive", "environment_configuration", "task_secret_missing"] :
      strcontains(
        google_monitoring_alert_policy.job_failures["ge-dev-main"].conditions[0].condition_threshold[0].filter,
        "metric.label.reason != \"${reason}\"",
      )
    ])
    error_message = "User-caused failure reasons do not page the operator."
  }

  assert {
    condition = (
      google_monitoring_uptime_check_config.public["site"].http_check[0].path == "/health"
      && google_monitoring_uptime_check_config.public["api"].http_check[0].path == "/health/api"
      && google_monitoring_uptime_check_config.public["api"].monitored_resource[0].labels.host == "dev.standardenvs.com"
    )
    error_message = "The uptime checks probe the public site and the API readiness route."
  }
}

run "each_repeated_work_alert_reads_its_own_metric" {
  command = plan

  variables {
    main_vm_enabled = true
    alert_email     = "ops@example.com"
  }

  assert {
    condition = (
      strcontains(google_monitoring_alert_policy.undrained_passes["ge-dev-main"].conditions[0].condition_threshold[0].filter, "logging.googleapis.com/user/${google_logging_metric.undrained_passes["ge-dev-main"].name}\"")
      && strcontains(google_monitoring_alert_policy.warning_flood["ge-dev-main"].conditions[0].condition_threshold[0].filter, "logging.googleapis.com/user/${google_logging_metric.warning_lines["ge-dev-main"].name}\"")
      && google_logging_metric.undrained_passes["ge-dev-main"].name != google_logging_metric.warning_lines["ge-dev-main"].name
    )
    error_message = "The start-pass alert reads ge/undrained_passes and the warning alert reads ge/warning_lines."
  }

  assert {
    condition = (
      google_monitoring_alert_policy.undrained_passes["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.undrained_passes["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 1
      && google_monitoring_alert_policy.undrained_passes["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "86400s"
      && google_monitoring_alert_policy.undrained_passes["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
      && google_monitoring_alert_policy.undrained_passes["ge-dev-main"].alert_strategy[0].auto_close == "86400s"
    )
    error_message = "The start-pass alert opens on a second undrained pass within a day and stays one incident between passes."
  }

  assert {
    condition = (
      google_monitoring_alert_policy.warning_flood["ge-dev-main"].conditions[0].condition_threshold[0].comparison == "COMPARISON_GT"
      && google_monitoring_alert_policy.warning_flood["ge-dev-main"].conditions[0].condition_threshold[0].threshold_value == 1000
      && google_monitoring_alert_policy.warning_flood["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].alignment_period == "3600s"
      && google_monitoring_alert_policy.warning_flood["ge-dev-main"].conditions[0].condition_threshold[0].aggregations[0].per_series_aligner == "ALIGN_SUM"
    )
    error_message = "The warning alert opens when one logger passes 1,000 lines in an hour."
  }
}

run "no_production_alerting_without_the_main_vm" {
  command = plan

  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }

  assert {
    condition = (
      length(google_logging_metric.error_lines) == 0
      && length(google_logging_metric.job_failures) == 0
      && length(google_logging_metric.warning_lines) == 0
      && length(google_logging_metric.undrained_passes) == 0
      && length(google_monitoring_alert_policy.undrained_passes) == 0
      && length(google_monitoring_alert_policy.warning_flood) == 0
      && length(google_monitoring_alert_policy.critical_lines) == 0
      && length(google_monitoring_uptime_check_config.public) == 0
      && length(google_monitoring_alert_policy.uptime) == 0
      && length(google_logging_metric.process_cpu) == 0
      && length(google_logging_metric.workflow_stalls) == 0
      && length(google_monitoring_dashboard.control_plane) == 0
      && length(google_monitoring_alert_policy.cloud_sql_cpu) == 0
      && length(google_monitoring_alert_policy.billing_failures) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_failures) == 0
      && length(google_monitoring_alert_policy.sandbox_bake_update_failures) == 0
      && length(google_monitoring_alert_policy.cloud_run_errors) == 0
    )
    error_message = "Alerting exists only with the main VM."
  }
}

run "the_dashboard_sends_what_monitoring_keeps" {
  command = plan

  assert {
    condition = alltrue([
      for tile in jsondecode(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json).mosaicLayout.tiles :
      lookup(tile, "xPos", 1) != 0
      && lookup(tile, "yPos", 1) != 0
      && tile.widget.xyChart.dataSets[0].targetAxis == "Y1"
    ])
    error_message = "Monitoring drops a zero position and adds the axis, so sending otherwise shows a diff on every plan."
  }
}

run "the_usage_charts_read_log_analytics" {
  command = plan

  assert {
    condition = (
      google_logging_project_bucket_config.default.bucket_id == "_Default"
      && google_logging_project_bucket_config.default.enable_analytics
      && google_logging_project_bucket_config.default.retention_days == 30
    )
    error_message = "The usage charts' SQL runs only on a Log Analytics bucket; retention stays 30 days."
  }

  assert {
    condition = length([
      for tile in jsondecode(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json).mosaicLayout.tiles :
      tile if can(tile.widget.xyChart.dataSets[0].timeSeriesQuery.opsAnalyticsQuery.sql)
    ]) == 6
    error_message = "Six usage charts read Log Analytics: online, areas, people, busiest, slowest, 5xx."
  }

  assert {
    condition = alltrue(flatten([
      for tile in jsondecode(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json).mosaicLayout.tiles : [
        for measure in try(tile.widget.xyChart.dataSets[0].measures, []) : lookup(measure, "column", "x") != ""
      ]
    ]))
    error_message = "Monitoring drops an empty measure column (2026-11-05 probe), so a count sends none."
  }

  assert {
    condition = alltrue(flatten([
      for tile in jsondecode(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json).mosaicLayout.tiles : [
        for dimension in try(tile.widget.xyChart.dataSets[0].dimensions, []) :
        lookup(dimension, "columnType", "") != "STRING" || lookup(dimension, "sortColumn", "") != dimension.column
      ]
    ]))
    error_message = "A top-N chart ranks its bins by a measure; sorting on its own label keeps the last N by name."
  }

  assert {
    condition = alltrue([
      for tile in jsondecode(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json).mosaicLayout.tiles :
      strcontains(tile.widget.xyChart.dataSets[0].timeSeriesQuery.opsAnalyticsQuery.sql, "NOT LIKE '/health%'")
      if strcontains(try(tile.widget.xyChart.dataSets[0].timeSeriesQuery.opsAnalyticsQuery.sql, ""), "AS route")
    ])
    error_message = "Every route chart leaves out the /health probes that uptime checks hit every minute."
  }

  assert {
    condition = (
      strcontains(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json, "api_request (")
      && strcontains(google_monitoring_dashboard.control_plane["ge-dev-main"].dashboard_json, "page_view (")
    )
    error_message = "The usage charts parse the API's api_request lines and the web's page_view lines."
  }
}

run "the_dashboard_reads_the_lines_the_code_writes" {
  command = plan

  assert {
    condition = (
      strcontains(google_logging_metric.process_cpu["ge-dev-main"].filter, "process_cpu percent=")
      && strcontains(google_logging_metric.process_cpu["ge-dev-main"].filter, "finish-worker")
      && strcontains(google_logging_metric.workflow_stalls["ge-dev-main"].filter, "Workflow task exceeded")
      && length(google_monitoring_dashboard.control_plane) == 1
    )
    error_message = "The dashboard's metrics read the worker logs, the finish worker included."
  }
}

run "sandbox_settings_off_reads_no_state_and_sets_no_metadata" {
  command = plan

  assert {
    condition = (
      length(data.terraform_remote_state.sandboxes) == 0
      && length([
        for key in keys(google_compute_instance.main_vm["ge-dev-main"].metadata) :
        key if startswith(key, "ge-sandbox-")
      ]) == 0
    )
    error_message = "With sandbox_settings_enabled off, no remote state is read and no ge-sandbox-* key is set."
  }
}

run "sandbox_settings_on_wires_nonempty_outputs_and_subscriptions" {
  command = plan

  variables {
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id           = "sandboxes-test"
        vms_subnetwork               = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
        launcher_account             = "se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com"
        gateway_account              = "se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com"
        outputs_bucket               = "test-sandbox-outputs"
        sandbox_secrets_bucket       = "test-sandbox-secrets"
        ssh_ca_key_version           = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
        environment_name             = "poc"
        gateway_domain               = ""
        sandbox_events_subscriptions = { dev = "projects/sandboxes-test/subscriptions/se-sandbox-events-dev", prod = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod" }

        sandbox_build_log_subscriptions  = { prod = "projects/sandboxes-test/subscriptions/se-sandbox-build-logs-prod" }
        sandbox_bake_events_subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      }
    }
  }

  assert {
    condition = {
      for key, value in google_compute_instance.main_vm["ge-dev-main"].metadata :
      key => value if startswith(key, "ge-sandbox-")
      } == {
      ge-sandbox-project          = "sandboxes-test"
      ge-sandbox-subnetwork       = "projects/sandboxes-test/regions/us-east1/subnetworks/se-sandboxes-vms"
      ge-sandbox-launcher-account = "se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com"
      ge-sandbox-gateway-account  = "se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com"
      ge-sandbox-outputs-bucket   = "test-sandbox-outputs"
      ge-sandbox-vault-bucket     = "test-sandbox-secrets"
      ge-sandbox-ssh-ca-key       = "projects/test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
      ge-sandbox-environment      = "poc"

      ge-sandbox-events-subscription      = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod"
      ge-sandbox-build-logs-subscription  = "projects/sandboxes-test/subscriptions/se-sandbox-build-logs-prod"
      ge-sandbox-bake-events-subscription = "projects/sandboxes-test/subscriptions/se-sandbox-host-bake-events"
      ge-sandbox-bake-job                 = "ge-sandbox-base-bake"
      ge-sandbox-bake-region              = "us-east1"
    }
    error_message = "Only non-empty sandbox outputs are set, with the prod subscriptions and bake job metadata; empty and absent ones stay out."
  }
}

run "sandbox_settings_on_before_the_bake_subscription_exists" {
  command = plan

  variables {
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_project_id = "sandboxes-test"
        sandbox_events_subscriptions = {
          prod = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod"
        }
      }
    }
  }

  assert {
    condition = {
      for key, value in google_compute_instance.main_vm["ge-dev-main"].metadata :
      key => value if startswith(key, "ge-sandbox-")
      } == {
      ge-sandbox-project             = "sandboxes-test"
      ge-sandbox-events-subscription = "projects/sandboxes-test/subscriptions/se-sandbox-events-prod"
    }
    error_message = "Legacy sandbox state passes through its existing metadata without adding a bake subscription."
  }
}

run "sandbox_settings_on_with_empty_outputs_sets_no_metadata" {
  command = plan

  variables {
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {}
    }
  }

  assert {
    condition = length([
      for key in keys(google_compute_instance.main_vm["ge-dev-main"].metadata) :
      key if startswith(key, "ge-sandbox-")
    ]) == 0
    error_message = "Empty sandboxes remote state adds no ge-sandbox-* metadata and does not fail the plan."
  }
}

run "a_subscription_map_without_prod_sets_no_key" {
  command = plan

  variables {
    sandbox_settings_enabled = true
  }

  override_data {
    target = data.terraform_remote_state.sandboxes[0]
    values = {
      outputs = {
        sandbox_events_subscriptions    = { dev = "projects/sandboxes-test/subscriptions/se-sandbox-events-dev" }
        sandbox_build_log_subscriptions = {}
      }
    }
  }

  assert {
    condition = length([
      for key in keys(google_compute_instance.main_vm["ge-dev-main"].metadata) :
      key if startswith(key, "ge-sandbox-")
    ]) == 0
    error_message = "Only the prod deployment's subscriptions reach the main VM."
  }
}
