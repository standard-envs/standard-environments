locals {
  instance_name               = "ge-${var.environment_name}-pg"
  runtime_service_account_id  = "ge-${var.environment_name}-runtime"
  migrator_service_account_id = "ge-${var.environment_name}-migrator"
  labels = {
    ge-managed = "true"
    ge-env     = var.environment_name
    ge-service = "control-plane-db"
  }
}

resource "google_service_account" "runtime" {
  account_id   = local.runtime_service_account_id
  display_name = "GE ${var.environment_name} database runtime"
}

resource "google_service_account" "migrator" {
  account_id   = local.migrator_service_account_id
  display_name = "GE ${var.environment_name} database migrator"
}

resource "google_project_iam_member" "runtime_cloud_sql_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runtime.email}"
}

resource "google_project_iam_member" "migrator_cloud_sql_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.migrator.email}"
}

resource "google_service_account_iam_member" "runtime_operator_impersonation" {
  service_account_id = google_service_account.runtime.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = var.operator_impersonator_member
}

resource "google_service_account_iam_member" "migrator_operator_impersonation" {
  service_account_id = google_service_account.migrator.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = var.operator_impersonator_member
}

resource "google_sql_database_instance" "this" {
  name                = local.instance_name
  project             = var.project_id
  region              = var.region
  database_version    = var.database_version
  deletion_protection = true

  settings {
    tier                        = var.tier
    edition                     = "ENTERPRISE"
    availability_type           = var.availability_type
    disk_type                   = "PD_SSD"
    disk_size                   = var.disk_size_gb
    disk_autoresize             = true
    disk_autoresize_limit       = 0
    deletion_protection_enabled = true
    connector_enforcement       = "REQUIRED"
    activation_policy           = "ALWAYS"
    user_labels                 = local.labels

    backup_configuration {
      enabled                        = true
      start_time                     = var.backup_start_time
      location                       = var.region
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7

      backup_retention_settings {
        retained_backups = 7
        retention_unit   = "COUNT"
      }
    }

    database_flags {
      name  = "cloudsql.iam_authentication"
      value = "on"
    }

    # 2026-10-27: a client dropped mid-transaction left its backend idle in transaction for
    # 94 minutes, blocking 53 sessions; Postgres now ends such a session after 10 minutes.
    database_flags {
      name  = "idle_in_transaction_session_timeout"
      value = "600000"
    }

    # STA-399 (2026-12-04): VibeLife publish taxonomy INSERT hit 30s lock_timeout with no holder
    # recorded; log waits longer than deadlock_timeout (1s) without restarting the instance.
    database_flags {
      name  = "log_lock_waits"
      value = "on"
    }

    dynamic "database_flags" {
      for_each = var.logical_decoding_enabled ? ["on"] : []
      content {
        name  = "cloudsql.logical_decoding"
        value = database_flags.value
      }
    }

    insights_config {
      query_insights_enabled  = true
      query_string_length     = 1024
      record_application_tags = true
      record_client_address   = false
    }

    ip_configuration {
      # Public stays for laptops; machines on `private_network` dial the private address.
      ipv4_enabled    = true
      private_network = var.private_network
      ssl_mode        = "ENCRYPTED_ONLY"
    }

    maintenance_window {
      day          = 7
      hour         = 8
      update_track = "stable"
    }
  }

  lifecycle {
    # Automatic growth is one-way; never plan replacement to shrink it back.
    ignore_changes = [settings[0].disk_size]
  }

  timeouts {
    create = "90m"
    update = "90m"
    delete = "90m"
  }
}

resource "google_sql_database" "ge" {
  name      = var.database_name
  project   = var.project_id
  instance  = google_sql_database_instance.this.name
  charset   = "UTF8"
  collation = var.database_collation

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_sql_user" "runtime" {
  project         = var.project_id
  name            = trimsuffix(google_service_account.runtime.email, ".gserviceaccount.com")
  instance        = google_sql_database_instance.this.name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

resource "google_sql_user" "migrator" {
  project         = var.project_id
  name            = trimsuffix(google_service_account.migrator.email, ".gserviceaccount.com")
  instance        = google_sql_database_instance.this.name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  database_roles  = ["cloudsqlsuperuser"]
  deletion_policy = "ABANDON"
}
