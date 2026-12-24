# The service's own database server, not the app's (infra/control-plane/dev): a job works on files an agent
# wrote, and its login could fill the table of locks, after which nobody can sign in to that server.
resource "google_sql_database_instance" "this" {
  name                = "${local.name}-pg"
  region              = var.region
  database_version    = "POSTGRES_18"
  deletion_protection = true

  settings {
    tier                        = "db-custom-1-3840"
    edition                     = "ENTERPRISE"
    availability_type           = "ZONAL"
    disk_type                   = "PD_SSD"
    disk_size                   = 10
    disk_autoresize             = true
    deletion_protection_enabled = true
    connector_enforcement       = "REQUIRED"

    # Backups, flags and maintenance are the app's server's (modules/cloud-sql), without its logical decoding.
    backup_configuration {
      enabled                        = true
      start_time                     = "07:00"
      location                       = var.region
      point_in_time_recovery_enabled = true
      transaction_log_retention_days = 7
      backup_retention_settings {
        retained_backups = 7
      }
    }

    dynamic "database_flags" {
      for_each = {
        "cloudsql.iam_authentication"         = "on"
        "idle_in_transaction_session_timeout" = "600000"
        "log_lock_waits"                      = "on"
      }
      content {
        name  = database_flags.key
        value = database_flags.value
      }
    }

    # The proxy beside the service and on a job's VM dials the public address. No network is let in.
    ip_configuration {
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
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
}

# Terraform cannot set Postgres grants, so grant_refinement.sql closes the database to everyone else (README.md).
resource "google_sql_database" "this" {
  name     = "refinement"
  instance = google_sql_database_instance.this.name
  charset  = "UTF8"

  lifecycle {
    prevent_destroy = true
  }
}

# The database made before on the app's server stays there. Terraform forgets it.
removed {
  from = google_sql_database.refinement

  lifecycle {
    destroy = false
  }
}

resource "google_sql_user" "service" {
  name            = trimsuffix(google_service_account.this["service"].email, ".gserviceaccount.com")
  instance        = google_sql_database_instance.this.name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

# The app's migrator account (infra/control-plane/dev) runs grant_refinement.sql, which makes roles.
resource "google_sql_user" "migrator" {
  name            = "ge-dev-migrator@${var.project_id}.iam"
  instance        = google_sql_database_instance.this.name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  database_roles  = ["cloudsqlsuperuser"]
  deletion_policy = "ABANDON"
}
