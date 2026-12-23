# Names only. The runtime reads these into GE_GCPBATCH__* settings.
output "project_id" { value = var.project_id }
output "region" { value = var.region }
output "network" { value = google_compute_network.vpc.name }
# Home-region subnet, kept for GE_GCPBATCH__SUBNETWORK compatibility.
output "subnetwork" { value = google_compute_subnetwork.subnet[var.region].name }
# region -> subnetwork name, one entry per candidate region (GE_GCPBATCH__PLACEMENTS).
output "subnetworks" {
  value = { for region, subnet in google_compute_subnetwork.subnet : region => subnet.name }
}
output "runner_service_account" { value = google_service_account.runner.email }
output "worker_service_account" { value = google_service_account.worker.email }
output "bucket" { value = google_storage_bucket.batch.name }
# Family self-links for GE_GCPBATCH__BOOT_IMAGE / GE_GCPBATCH__DATASET_BOOT_IMAGES.
output "boot_image" {
  value = "projects/${var.boot_image_project}/global/images/family/${var.boot_image_family}"
}
output "dataset_boot_images" {
  value = {
    for k, d in var.datasets :
    k => "projects/${coalesce(d.boot_image_project, var.project_id)}/global/images/family/${d.boot_image_family}"
  }
}
output "kernel_boot_images" {
  value = {
    for k, d in var.kernel_boot_images :
    k => "projects/${coalesce(d.boot_image_project, var.project_id)}/global/images/family/${d.boot_image_family}"
  }
}
output "registry" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.ge.repository_id}" }
# Passed as `--registry` to the private team operator build.
output "team_operator_registry" { value = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.team_operator.repository_id}" }
# Notification topic every Batch job names, and each deployment's pull subscription.
output "batch_events_topic" { value = google_pubsub_topic.batch_events.id }
output "batch_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.batch_events : deployment => sub.id }
}
# Live-relay object-write topic, and each deployment's pull subscription.
output "relay_events_topic" { value = google_pubsub_topic.relay_events.id }
output "relay_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.relay_events : deployment => sub.id }
}
