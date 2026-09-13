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

run "runtime_edge_stages_without_changing_the_active_origin" {
  command = apply

  variables {
    runtime_edge_domain = "runtime.example.com"
  }

  assert {
    condition = (
      google_cloud_run_v2_service.runtime_proxy.ingress == "INGRESS_TRAFFIC_ALL" &&
      output.runtime_gateway_url == google_cloud_run_v2_service.runtime_proxy.uri &&
      output.runtime_edge_url == "https://runtime.example.com" &&
      google_compute_backend_service.runtime_edge[0].security_policy == google_compute_security_policy.runtime_edge[0].id &&
      one([for backend in google_compute_backend_service.runtime_edge[0].backend : backend.group]) == google_compute_region_network_endpoint_group.runtime_edge[0].id &&
      google_compute_url_map.runtime_edge[0].default_service == google_compute_backend_service.runtime_edge[0].id &&
      google_compute_target_https_proxy.runtime_edge[0].url_map == google_compute_url_map.runtime_edge[0].id &&
      one(google_compute_target_https_proxy.runtime_edge[0].ssl_certificates) == google_compute_managed_ssl_certificate.runtime_edge[0].id &&
      google_compute_global_forwarding_rule.runtime_edge[0].ip_address == google_compute_global_address.runtime_edge[0].address &&
      google_compute_global_forwarding_rule.runtime_edge[0].target == google_compute_target_https_proxy.runtime_edge[0].id &&
      google_compute_target_https_proxy.runtime_edge[0].ssl_policy == google_compute_ssl_policy.runtime_edge[0].id &&
      google_compute_ssl_policy.runtime_edge[0].min_tls_version == "TLS_1_2" &&
      google_compute_ssl_policy.runtime_edge[0].profile == "MODERN" &&
      google_compute_backend_service.runtime_edge[0].log_config[0].sample_rate == 0.1
    )
    error_message = "Staging the edge must leave the active runtime origin unchanged while wiring Cloud Armor in front of the serverless NEG."
  }

  assert {
    condition = anytrue([
      for rule in google_compute_security_policy.runtime_edge[0].rule :
      rule.action == "rate_based_ban" &&
      rule.rate_limit_options[0].enforce_on_key == "IP" &&
      rule.rate_limit_options[0].exceed_action == "deny(429)" &&
      rule.rate_limit_options[0].ban_duration_sec == 300 &&
      rule.rate_limit_options[0].rate_limit_threshold[0].count == 6000 &&
      rule.rate_limit_options[0].rate_limit_threshold[0].interval_sec == 60 &&
      rule.rate_limit_options[0].ban_threshold[0].count == 12000 &&
      rule.rate_limit_options[0].ban_threshold[0].interval_sec == 60
    ])
    error_message = "The runtime edge must preserve the shared-NAT fleet while rejecting abusive source IPs."
  }
}

run "runtime_edge_is_absent_by_default" {
  command = plan

  variables {
    runtime_edge_domain = null
  }

  assert {
    condition = (
      length(google_project_service.compute) == 0 &&
      length(google_compute_global_address.runtime_edge) == 0 &&
      length(google_compute_backend_service.runtime_edge) == 0 &&
      output.runtime_edge_url == null &&
      output.runtime_edge_ip == null &&
      output.runtime_gateway_url == google_cloud_run_v2_service.runtime_proxy.uri
    )
    error_message = "The default configuration must preserve the existing runtime without provisioning edge resources."
  }
}

run "runtime_edge_cutover_moves_the_output_before_restricting_ingress" {
  command = plan

  variables {
    runtime_edge_domain          = "runtime.example.com"
    runtime_edge_cutover_enabled = true
  }

  assert {
    condition = (
      google_cloud_run_v2_service.runtime_proxy.ingress == "INGRESS_TRAFFIC_ALL" &&
      output.runtime_gateway_url == "https://runtime.example.com"
    )
    error_message = "Cutover must move callers to the protected hostname while existing direct-origin jobs can drain."
  }
}

run "runtime_edge_ingress_restriction_closes_the_direct_origin" {
  command = plan

  variables {
    runtime_edge_domain             = "runtime.example.com"
    runtime_edge_cutover_enabled    = true
    runtime_edge_ingress_restricted = true
  }

  assert {
    condition = (
      google_cloud_run_v2_service.runtime_proxy.ingress == "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" &&
      output.runtime_gateway_url == "https://runtime.example.com"
    )
    error_message = "Ingress restriction must close the direct origin only after the protected output is active."
  }
}

run "runtime_edge_cutover_requires_a_domain" {
  command = plan

  variables {
    runtime_edge_domain          = null
    runtime_edge_cutover_enabled = true
  }

  expect_failures = [var.runtime_edge_cutover_enabled]
}

run "runtime_edge_ingress_restriction_requires_cutover" {
  command = plan

  variables {
    runtime_edge_domain             = "runtime.example.com"
    runtime_edge_cutover_enabled    = false
    runtime_edge_ingress_restricted = true
  }

  expect_failures = [var.runtime_edge_ingress_restricted]
}

run "runtime_edge_ban_threshold_cannot_undercut_throttling" {
  command = plan

  variables {
    runtime_edge_rate_limit_requests_per_minute = 6000
    runtime_edge_ban_requests_per_minute        = 5999
  }

  expect_failures = [var.runtime_edge_ban_requests_per_minute]
}

run "runtime_edge_control_overrides_reach_the_policy" {
  command = plan

  variables {
    runtime_edge_domain                         = "runtime.example.com"
    runtime_edge_log_sample_rate                = 0.25
    runtime_edge_rate_limit_requests_per_minute = 9000
    runtime_edge_ban_requests_per_minute        = 18000
  }

  assert {
    condition = (
      google_compute_backend_service.runtime_edge[0].log_config[0].sample_rate == 0.25 &&
      one([
        for rule in google_compute_security_policy.runtime_edge[0].rule :
        rule.rate_limit_options[0]
        if rule.action == "rate_based_ban"
      ]).rate_limit_threshold[0].count == 9000 &&
      one([
        for rule in google_compute_security_policy.runtime_edge[0].rule :
        rule.rate_limit_options[0]
        if rule.action == "rate_based_ban"
      ]).ban_threshold[0].count == 18000
    )
    error_message = "Edge logging and abuse-threshold overrides must reach the deployed controls."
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
