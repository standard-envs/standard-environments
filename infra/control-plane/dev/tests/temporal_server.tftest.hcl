mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

run "temporal_server_contract" {
  command = plan

  override_resource {
    target          = google_iam_workload_identity_pool.github_migrations
    override_during = plan
    values = {
      name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
    }
  }

  assert {
    condition     = module.temporal_server.instance_name == "ge-dev-temporal"
    error_message = "The Temporal server is the one named VM."
  }

  assert {
    condition     = module.temporal_server.zone == "us-east1-b"
    error_message = "The Temporal server sits beside ge-dev-pg in us-east1."
  }

  assert {
    condition     = length(module.temporal_server.tailscale_authkey_secret) > 0
    error_message = "The tailnet key has a Secret Manager home the VM can read."
  }

  assert {
    condition = (
      module.temporal_server.tls_secret_prefix == "ge-dev-temporal-tls"
      && contains(module.temporal_server.tls_secrets_server_reads, "ge-dev-temporal-tls-server-key")
      && !contains(module.temporal_server.tls_secrets_server_reads, "ge-dev-temporal-tls-ca-key")
    )
    error_message = "The VM reads its own certificate and key, never the CA key that mints client certificates."
  }
}
