output "instance_name" {
  value = module.ge_database.instance_name
}

output "instance_connection_name" {
  value = module.ge_database.instance_connection_name
}

output "database_name" {
  value = module.ge_database.database_name
}

output "database_version" {
  value = module.ge_database.database_version
}

output "tier" {
  value = module.ge_database.tier
}

output "initial_disk_size_gb" {
  value = module.ge_database.initial_disk_size_gb
}

output "availability_type" {
  value = module.ge_database.availability_type
}

output "runtime_service_account" {
  value = module.ge_database.runtime_service_account
}

output "runtime_database_user" {
  value = module.ge_database.runtime_database_user
}

output "migrator_service_account" {
  value = module.ge_database.migrator_service_account
}

output "migrator_database_user" {
  value = module.ge_database.migrator_database_user
}

output "migration_workload_identity_provider" {
  value = google_iam_workload_identity_pool_provider.github_migrations.name
}

output "main_vm_instance" {
  value = one([for vm in google_compute_instance.main_vm : vm.name])
}

output "main_vm_zone" {
  value = local.main_vm_zone
}

output "main_vm_release_bucket" {
  value = one([for bucket in google_storage_bucket.main_vm_release : bucket.name])
}

output "deployer_service_account" {
  value = one([for account in google_service_account.deployer : account.email])
}

output "sandbox_baker_service_account" {
  value = one([for account in google_service_account.sandbox_baker : account.email])
}

output "sandbox_bake_job" {
  value = one([for job in google_cloud_run_v2_job.sandbox_bake : job.name])
}

output "sandbox_bake_region" {
  value = one([for job in google_cloud_run_v2_job.sandbox_bake : job.location])
}

output "deploy_workload_identity_provider" {
  value = one([for provider in google_iam_workload_identity_pool_provider.github_deploy : provider.name])
}

output "main_vm_egress_ip" {
  description = "The main VM's fixed egress address."
  value       = one([for address in google_compute_address.main_vm_egress : address.address])
}

# The worker's GE_WORKER_PLUGIN_RUN_SERVICE_ACCOUNT: the one reader of each run's secret.
output "plugin_run_service_account" {
  value = google_service_account.plugin_run.email
}

# GE_API_REVIEW_RUNNERS_SERVICE_ACCOUNT: the account a review runner's Batch VM runs as.
output "review_runner_service_account" {
  value = google_service_account.review_runner.email
}

# Each deployment's pull subscription for Cloud Run execution-end events.
output "run_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.run_events : deployment => sub.id }
}

# The topic Batch plugin jobs publish to, and each deployment's pull subscription on it.
output "plugin_batch_events_topic" {
  value = google_pubsub_topic.plugin_batch_events.id
}

output "plugin_batch_events_subscriptions" {
  value = { for deployment, sub in google_pubsub_subscription.plugin_batch_events : deployment => sub.id }
}

output "search_v2_builder_database_user" {
  value = one([for user in google_sql_user.search_v2_builder : user.name])
}

output "search_v2_build_job" {
  value = one([for job in google_cloud_run_v2_job.search_v2_build : job.name])
}

output "search_v2_build_region" {
  value = one([for job in google_cloud_run_v2_job.search_v2_build : job.location])
}
