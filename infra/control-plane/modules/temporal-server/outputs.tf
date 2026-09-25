output "instance_name" {
  value = google_compute_instance.server.name
}

output "zone" {
  value = google_compute_instance.server.zone
}

output "service_account" {
  value = google_service_account.server.email
}

output "database_user" {
  value = google_sql_user.server.name
}

output "tailscale_authkey_secret" {
  value = google_secret_manager_secret.tailscale_authkey.secret_id
}
