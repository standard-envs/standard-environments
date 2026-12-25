# Names only (README, Outputs).
output "sandbox_project_id" { value = var.sandbox_project_id }
output "environment_name" { value = var.environment_name }
output "network" { value = google_compute_network.sandboxes.id }
output "vms_subnetwork" { value = google_compute_subnetwork.vms.id }
output "gateway_subnetwork" { value = google_compute_subnetwork.gateway.id }
output "launcher_account" { value = google_service_account.launcher.email }
output "gateway_account" { value = google_service_account.gateway.email }
output "gateway_repository" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.gateway.repository_id}" }
# Google makes version 1 with the key, and signing calls name a version, never the key.
output "ssh_ca_key_version" { value = "${google_kms_crypto_key.ssh_ca.id}/cryptoKeyVersions/1" }
output "outputs_bucket" { value = google_storage_bucket.outputs.name }
output "sandbox_secrets_bucket" { value = google_storage_bucket.sandbox_secrets.name }
output "sandbox_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.sandbox_events : deployment => sub.id }
}
output "sandbox_build_log_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.sandbox_build_logs : deployment => sub.id }
}
