locals {
  zero_pilot = var.zero_enabled ? toset(["ge-dev-zero"]) : toset([])
  # Every boot-read metadata key in one map so ge-startup-hash moves whenever any of them changes.
  zero_boot_metadata = {
    for name in local.zero_pilot : name => {
      ge-zero-env-secret     = google_secret_manager_secret.zero_env[name].secret_id
      ge-zero-registry       = "${var.region}-docker.pkg.dev"
      ge-zero-release-bucket = try(google_storage_bucket.main_vm_release["ge-dev-main"].name, "")
      ge-zero-release        = file("${path.module}/../../zero/ge-zero-release.sh")
      ge-zero-start          = file("${path.module}/../../zero/start.sh")
      ge-zero-compose        = file("${path.module}/../../zero/compose.yaml")
      startup-script         = file("${path.module}/../../zero/startup.sh")
    }
  }
}

variable "zero_enabled" {
  description = "Create the self-hosted Zero pilot and enable Cloud SQL logical decoding; requires a reviewed plan and database restart window."
  type        = bool
  default     = false
}

variable "zero_image" {
  description = "Immutable Artifact Registry image digest built from services/zero/Dockerfile."
  type        = string
  default     = ""
  validation {
    condition     = var.zero_image == "" || can(regex("@sha256:[0-9a-f]{64}$", var.zero_image))
    error_message = "zero_image must be an immutable image digest."
  }
}

resource "google_service_account" "zero" {
  for_each     = local.zero_pilot
  account_id   = each.key
  display_name = "GE Zero read replica pilot"
}

resource "google_project_iam_member" "zero" {
  for_each = var.zero_enabled ? toset(["roles/cloudsql.client", "roles/cloudsql.instanceUser", "roles/logging.logWriter"]) : toset([])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.zero["ge-dev-zero"].email}"
}

resource "google_sql_user" "zero" {
  for_each        = local.zero_pilot
  project         = var.project_id
  name            = trimsuffix(google_service_account.zero[each.key].email, ".gserviceaccount.com")
  instance        = module.ge_database.instance_name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret" "zero_env" {
  for_each  = local.zero_pilot
  secret_id = "${each.key}-env"
  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "zero_env" {
  for_each  = local.zero_pilot
  secret_id = google_secret_manager_secret.zero_env[each.key].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.zero[each.key].email}"
}

resource "google_artifact_registry_repository_iam_member" "zero_pull" {
  for_each   = local.zero_pilot
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.zero[each.key].email}"
}

# Deploy writes zero.json to the release bucket; the Zero VM reads that one object.
# The bucket resource, never its name, so Zero can only point at a bucket this project owns.
# The "" fallback never applies: with the main VM off, the instance's main_vm_enabled
# precondition fails the whole plan, so no binding with an empty bucket is created
# (tests/zero.tftest.hcl, zero_needs_the_owned_release_bucket).
resource "google_storage_bucket_iam_member" "zero_reads_release" {
  for_each = local.zero_pilot
  bucket   = try(google_storage_bucket.main_vm_release["ge-dev-main"].name, "")
  role     = "roles/storage.objectViewer"
  member   = "serviceAccount:${google_service_account.zero[each.key].email}"
  condition {
    title      = "zero.json only"
    expression = "resource.name == \"projects/_/buckets/${try(google_storage_bucket.main_vm_release["ge-dev-main"].name, "")}/objects/zero.json\""
  }
}

resource "google_compute_firewall" "zero_iap_ssh" {
  for_each      = local.zero_pilot
  name          = "${each.key}-iap-ssh"
  project       = var.project_id
  network       = google_compute_network.app.name
  source_ranges = [local.iap_tcp_source]
  target_tags   = [each.key]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

resource "google_compute_instance" "zero" {
  for_each     = local.zero_pilot
  name         = each.key
  project      = var.project_id
  zone         = "us-east1-b"
  machine_type = "e2-standard-2"
  tags         = [each.key]
  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
      type  = "pd-balanced"
    }
  }
  attached_disk {
    source      = google_compute_disk.zero_data[each.key].id
    device_name = "ge-zero-data"
  }
  network_interface {
    subnetwork = google_compute_subnetwork.app.id
    access_config {}
  }
  service_account {
    email  = google_service_account.zero[each.key].email
    scopes = ["cloud-platform"]
  }
  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }
  metadata = merge(
    {
      enable-oslogin          = "TRUE"
      block-project-ssh-keys  = "TRUE"
      enable-guest-attributes = "TRUE"
      ge-zero-image           = var.zero_image
      ge-startup-hash         = sha256(jsonencode(local.zero_boot_metadata[each.key]))
    },
    local.zero_boot_metadata[each.key],
  )
  allow_stopping_for_update = true
  lifecycle {
    precondition {
      condition     = var.zero_image != "" && var.region == "us-east1"
      error_message = "Zero pilot requires an immutable image and the approved us-east1 region."
    }
    precondition {
      condition     = var.main_vm_enabled
      error_message = "Zero takes releases from the main VM's release bucket; enable the main VM first."
    }
  }
  depends_on = [google_secret_manager_secret_iam_member.zero_env, google_artifact_registry_repository_iam_member.zero_pull]
}

resource "google_compute_disk" "zero_data" {
  for_each = local.zero_pilot
  name     = "${each.key}-data"
  project  = var.project_id
  zone     = "us-east1-b"
  type     = "pd-ssd"
  size     = 50
}

output "zero_service_account" {
  value = var.zero_enabled ? google_service_account.zero["ge-dev-zero"].email : null
}

resource "google_compute_firewall" "zero_from_main" {
  for_each    = local.zero_pilot
  name        = "${each.key}-from-main"
  project     = var.project_id
  network     = google_compute_network.app.name
  source_tags = [local.app_vm_tag]
  target_tags = [each.key]
  allow {
    protocol = "tcp"
    ports    = ["4848"]
  }
}

output "zero_internal_ip" {
  value = var.zero_enabled ? google_compute_instance.zero["ge-dev-zero"].network_interface[0].network_ip : null
}

# `mise run zero:release` points this VM at a release by hand, as Deploy does.
output "zero_instance" {
  value = var.zero_enabled ? google_compute_instance.zero["ge-dev-zero"].name : null
}

output "zero_zone" {
  value = var.zero_enabled ? google_compute_instance.zero["ge-dev-zero"].zone : null
}

locals {
  # Checkpoints keep up to max_wal_size (1504 MB) and 1 GiB fired on every write burst
  # (peak 1.4 GiB, 2026-11-03); storage autoresize, unlimited, covers disk utilization.
  # The measurement stays beside the threshold so the next change can check it.
  zero_storage_alerts = {
    for key, alert in {
      database_wal = {
        enabled = var.zero_enabled
        server  = module.ge_database.instance_name
        text    = "Cloud SQL WAL stayed above twice what checkpoints keep for five minutes. Something is likely holding it, most often the Zero logical slot, though a long heavy write burst can also exceed max_wal_size, which is a soft limit. Inspect pg_replication_slots retained bytes and consumer lag using infra/zero/README.md. Preserve replication slots while diagnosing."
      }
      # This server has no Zero slot, so its alert doesn't depend on Zero.
      refinement_wal = {
        enabled = var.main_vm_enabled
        server  = local.refinement_server
        text    = "Cloud SQL WAL stayed above 3 GiB for five minutes. This server has no Zero slot. A long heavy write burst can exceed max_wal_size, which is a soft limit. Look for the writer in pg_stat_activity, for a slot in pg_replication_slots and for files not archived in pg_stat_archiver."
      }
      } : key => merge(alert, {
        name      = "${alert.server} WAL above 3 GiB"
        metric    = "cloudsql.googleapis.com/database/disk/bytes_used_by_data_type"
        selector  = " AND metric.labels.data_type = \"Wal\""
        threshold = 3221225472
    }) if alert.enabled
  }
}

resource "google_monitoring_alert_policy" "zero_storage" {
  for_each              = local.zero_storage_alerts
  display_name          = each.value.name
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = each.value.name
    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${each.value.server}\" AND metric.type = \"${each.value.metric}\"${each.value.selector}"
      comparison      = "COMPARISON_GT"
      threshold_value = each.value.threshold
      duration        = "300s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }
  alert_strategy {
    auto_close = "1800s"
  }
  documentation {
    content   = each.value.text
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}
