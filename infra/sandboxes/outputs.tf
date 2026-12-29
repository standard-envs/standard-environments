# Names only (README, Outputs).
output "sandbox_project_id" { value = var.sandbox_project_id }
output "environment_name" { value = var.environment_name }
output "network" { value = google_compute_network.sandboxes.id }
output "vms_subnetwork" { value = google_compute_subnetwork.vms.id }
output "gateway_subnetwork" { value = google_compute_subnetwork.gateway.id }
output "launcher_account" { value = google_service_account.launcher.email }
output "gateway_account" { value = google_service_account.gateway.email }
output "gateway_repository" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.gateway.repository_id}" }
# The gateway reads this resource name itself; no secret version lives in state.
output "proxy_ca_secret" { value = google_secret_manager_secret.proxy_ca.id }
# Google makes version 1 with the key, and signing calls name a version, never the key.
output "ssh_ca_key_version" { value = "${google_kms_crypto_key.ssh_ca.id}/cryptoKeyVersions/1" }
output "outputs_bucket" { value = google_storage_bucket.outputs.name }
output "sandbox_secrets_bucket" { value = google_storage_bucket.sandbox_secrets.name }
output "sandbox_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.sandbox_events : deployment => sub.id }
}
output "sandbox_bake_events_subscription" { value = google_pubsub_subscription.bake_events.id }
output "sandbox_build_log_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.sandbox_build_logs : deployment => sub.id }
}
output "gateway_public_address" {
  value = var.gateway_enabled ? google_compute_global_address.gateway["enabled"].address : null
}
output "gateway_domain" {
  value = var.gateway_enabled ? var.gateway_domain : null
}
output "gateway_audience" {
  value = var.gateway_enabled ? var.gateway_audience : null
}
output "gateway_internal_address" {
  value = var.gateway_enabled ? "gateway.se-sandboxes.internal:${local.gateway_inside_port}" : null
}
output "gateway_instance_template" {
  value = var.gateway_enabled ? google_compute_instance_template.gateway["enabled"].name : null
}
output "gateway_instance_group" {
  value = var.gateway_enabled ? google_compute_instance_group.gateway["enabled"].name : null
}
output "gateway_dns_zone" {
  value = var.gateway_enabled ? google_dns_managed_zone.sandboxes_internal["enabled"].name : null
}
output "gateway_dns_name" {
  value = var.gateway_enabled ? google_dns_record_set.gateway["enabled"].name : null
}
