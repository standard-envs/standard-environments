mock_provider "google" {}
mock_provider "random" {}

variables {
  project_id               = "ge-security-test"
  openrouter_api_key       = "synthetic-test-only"
  cheaperinference_api_key = "synthetic-ci-test-only"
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
