# Names only. The runtime reads these into GE_GCPBATCH__* settings.
output "project_id" { value = var.project_id }
output "region" { value = var.region }
output "network" { value = google_compute_network.vpc.name }
output "subnetwork" { value = google_compute_subnetwork.subnet.name }
output "instance_template" { value = google_compute_instance_template.runner.self_link }
output "runner_service_account" { value = google_service_account.runner.email }
output "worker_service_account" { value = google_service_account.worker.email }
output "bucket" { value = google_storage_bucket.batch.name }
output "registry" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.ge.repository_id}" }

# Platform compute credential. Import into the vault as `platform/gcp/<project>`;
# never into a job environment. WIF replaces this key later (debt recorded in 121).
output "worker_service_account_key_json" {
  value     = base64decode(google_service_account_key.worker.private_key)
  sensitive = true
}
