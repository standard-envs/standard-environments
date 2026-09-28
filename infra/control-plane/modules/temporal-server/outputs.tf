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

output "tls_secret_prefix" {
  value = local.tls_secret_prefix
}

output "tls_secrets_server_reads" {
  value = [for name, grant in google_secret_manager_secret_iam_member.server_reads_tls : "${local.tls_secret_prefix}-${name}"]
}

output "network_self_link" {
  value = google_compute_network.this.self_link
}

output "internal_ip" {
  value = google_compute_instance.server.network_interface[0].network_ip
}

output "client_firewall_ranges" {
  value = flatten([for rule in google_compute_firewall.allow_clients : tolist(rule.source_ranges)])
}
