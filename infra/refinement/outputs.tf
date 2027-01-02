# What the private repository's Deploy needs, none of it secret: Deploy's log is public.
output "deploy" {
  value = {
    service            = google_cloud_run_v2_service.refinement.name
    service_url        = google_cloud_run_v2_service.refinement.uri
    images             = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
    deployer           = google_service_account.this["deployer"].email
    identity_source    = google_iam_workload_identity_pool_provider.deploy.name
    job_account        = google_service_account.this["job"].email
    worker_account     = trimprefix(local.worker_member, "serviceAccount:")
    job_topic          = google_pubsub_topic.job_events.id
    bucket             = google_storage_bucket.files.name
    pack_upload_signer = google_service_account.this["signer"].email
    database           = google_sql_database.refinement.name
    # The connection name, for the proxy beside the service and the updates job.
    database_instance = "${var.project_id}:${var.region}:${var.cloud_sql_instance}"
    updates_job       = google_cloud_run_v2_job.updates.name
    job_keys_secret   = google_secret_manager_secret.job_keys.secret_id
    push_account      = google_service_account.this["push"].email
    # Where the app's own Batch machines run, made by infra/gcpbatch. Only us-east1's subnet has no region in its name.
    job_network = "projects/${var.project_id}/global/networks/ge-batch-vpc"
    job_subnet  = "projects/${var.project_id}/regions/${var.region}/subnetworks/ge-batch-subnet"
  }
}

output "event_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.app : deployment => sub.id }
}
