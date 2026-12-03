mock_provider "google" {
  override_during = plan
  mock_resource "google_service_account" {
    defaults = {
      name  = "projects/ge-security-test/serviceAccounts/mock-control@ge-security-test.iam.gserviceaccount.com"
      email = "ge-litellm-poc@ge-security-test.iam.gserviceaccount.com"
    }
  }
  mock_resource "google_sql_database_instance" {
    defaults = {
      connection_name = "project:region:instance"
    }
  }
}
mock_provider "random" {
  override_during = plan
  mock_resource "random_password" {
    defaults = {
      result = "abc+def/@?"
    }
  }
}

variables {
  project_id               = "ge-security-test"
  openrouter_api_key       = "synthetic-test-only"
  cheaperinference_api_key = "synthetic-ci-test-only"
  catalog_sync_image       = "example.invalid/catalog-sync@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  runtime_proxy_image      = "us-east1-docker.pkg.dev/ge-security-test/ge/gateway-runtime@sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}

run "gateway_direct_url_uses_socket_and_secret" {
  command = plan

  assert {
    condition     = nonsensitive(google_secret_manager_secret_version.direct_database_url.secret_data) == "postgresql://litellm:abc%2Bdef%2F%40%3F@%2Fcloudsql%2Fproject%3Aregion%3Ainstance/litellm"
    error_message = "DIRECT_URL must encode the Cloud SQL socket in the libpq URI authority."
  }

  assert {
    condition     = nonsensitive(google_secret_manager_secret_version.database_url.secret_data) == "postgresql://litellm:abc%2Bdef%2F%40%3F@localhost/litellm?host=/cloudsql/project:region:instance"
    error_message = "DATABASE_URL must retain Prisma's socket query parameter."
  }

  assert {
    condition     = google_secret_manager_secret_version.direct_database_url.deletion_policy == "ABANDON" && google_secret_manager_secret_version.direct_database_url.enabled
    error_message = "The direct URL version must stay enabled and be retained when replaced."
  }

  assert {
    condition     = google_secret_manager_secret_version.direct_database_url.secret == "projects/ge-security-test/secrets/ge-litellm-poc-direct-database-url"
    error_message = "The direct URL version must belong to the secret read by the gateway."
  }

  assert {
    condition = (
      google_secret_manager_secret_iam_member.gateway_reads["direct-database-url"].secret_id == "projects/ge-security-test/secrets/ge-litellm-poc-direct-database-url" &&
      google_secret_manager_secret_iam_member.gateway_reads["direct-database-url"].member == "serviceAccount:ge-litellm-poc@ge-security-test.iam.gserviceaccount.com"
    )
    error_message = "The direct URL secret grant must target the gateway account and its secret."
  }

  assert {
    condition = alltrue([
      for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env :
      env.value_source[0].secret_key_ref[0].version == "latest" if length(env.value_source) > 0
    ])
    error_message = "Gateway secret-backed environment variables must use the latest version."
  }

  assert {
    condition = (
      one([for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env : env.value_source[0].secret_key_ref[0].secret if env.name == "DIRECT_URL"]) == google_secret_manager_secret.gateway["direct-database-url"].secret_id &&
      one([for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env : env.value_source[0].secret_key_ref[0].secret if env.name == "DATABASE_URL"]) == google_secret_manager_secret.gateway["database-url"].secret_id &&
      one([for env in google_cloud_run_v2_service.gateway.template[0].containers[0].env : env.value_source[0].secret_key_ref[0].secret if env.name == "LITELLM_DATABASE_URL"]) == google_secret_manager_secret.gateway["database-url"].secret_id &&
      google_secret_manager_secret_iam_member.gateway_reads["direct-database-url"].role == "roles/secretmanager.secretAccessor"
    )
    error_message = "DIRECT_URL, LITELLM_DATABASE_URL, and Prisma's DATABASE_URL must use their own secrets."
  }
}
