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

output "hosted_vm_ip" {
  description = "Point the hosted hostname's A record here."
  value       = one([for address in google_compute_address.hosted_vm : address.address])
}

output "hosted_vm_name" {
  value = one([for vm in google_compute_instance.hosted_vm : vm.name])
}

output "hosted_vm_zone" {
  value = one([for vm in google_compute_instance.hosted_vm : vm.zone])
}
