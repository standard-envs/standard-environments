output "instance_name" {
  value = google_sql_database_instance.this.name
}

output "instance_connection_name" {
  value = google_sql_database_instance.this.connection_name
}

output "database_name" {
  value = google_sql_database.ge.name
}

output "database_collation" {
  value = google_sql_database.ge.collation
}

output "database_version" {
  value = google_sql_database_instance.this.database_version
}

output "tier" {
  value = google_sql_database_instance.this.settings[0].tier
}

output "initial_disk_size_gb" {
  value = var.disk_size_gb
}

output "availability_type" {
  value = google_sql_database_instance.this.settings[0].availability_type
}

output "runtime_service_account" {
  value = google_service_account.runtime.email
}

output "runtime_database_user" {
  value = google_sql_user.runtime.name
}

output "migrator_service_account" {
  value = google_service_account.migrator.email
}

output "migrator_database_user" {
  value = google_sql_user.migrator.name
}

output "logical_decoding_enabled" {
  value = var.logical_decoding_enabled
}

output "connector_enforcement" {
  value = google_sql_database_instance.this.settings[0].connector_enforcement
}

output "idle_in_transaction_session_timeout_ms" {
  value = one([
    for flag in google_sql_database_instance.this.settings[0].database_flags : flag.value
    if flag.name == "idle_in_transaction_session_timeout"
  ])
}

output "log_lock_waits" {
  value = one([
    for flag in google_sql_database_instance.this.settings[0].database_flags : flag.value
    if flag.name == "log_lock_waits"
  ])
}
