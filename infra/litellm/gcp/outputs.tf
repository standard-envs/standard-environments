output "gateway_url" {
  description = "IAM-authenticated LiteLLM management origin."
  value       = google_cloud_run_v2_service.gateway.uri
}

output "runtime_gateway_url" {
  description = "Public inference-only origin for job virtual keys."
  value       = google_cloud_run_v2_service.runtime_proxy.uri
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

output "openrouter_catalog_sync_job" {
  value = google_cloud_run_v2_job.openrouter_catalog_sync.name
}

output "openrouter_catalog_sync_schedule" {
  value = google_cloud_scheduler_job.openrouter_catalog_sync.name
}
