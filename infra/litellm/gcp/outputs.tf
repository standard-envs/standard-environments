output "gateway_url" {
  description = "IAM-authenticated LiteLLM management origin."
  value       = google_cloud_run_v2_service.gateway.uri
}

output "runtime_gateway_url" {
  description = "Active public inference-only origin for job virtual keys."
  value       = var.runtime_edge_cutover_enabled ? "https://${var.runtime_edge_domain}" : google_cloud_run_v2_service.runtime_proxy.uri
}

output "runtime_edge_url" {
  description = "Staged protected runtime origin; null until runtime_edge_domain is configured."
  value       = local.runtime_edge_enabled ? "https://${var.runtime_edge_domain}" : null
}

output "runtime_edge_ip" {
  description = "Reserved IPv4 address to publish in DNS before runtime edge cutover."
  value       = one(google_compute_global_address.runtime_edge[*].address)
}

output "management_client_service_account" {
  description = "Canonical API/worker identity for LiteLLM management calls."
  value       = google_service_account.control_plane.email
}

output "master_key_secret" {
  description = "gcloud secrets versions access latest --secret=<this> prints the master key."
  value       = google_secret_manager_secret.gateway["master-key"].secret_id
}

output "sql_connection_name" {
  value = google_sql_database_instance.litellm.connection_name
}

output "catalog_sync_job" {
  value = google_cloud_run_v2_job.catalog_sync.name
}

output "catalog_sync_schedule" {
  value = google_cloud_scheduler_job.catalog_sync.name
}
