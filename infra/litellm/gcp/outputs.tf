output "gateway_url" {
  value = google_cloud_run_v2_service.gateway.uri
}

output "master_key_secret" {
  description = "gcloud secrets versions access latest --secret=<this> prints the master key."
  value       = google_secret_manager_secret.gateway["master-key"].secret_id
}

output "sql_connection_name" {
  value = google_sql_database_instance.litellm.connection_name
}
