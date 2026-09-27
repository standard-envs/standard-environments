# The hosted dev VM (invite friends, KTD6): one e2-medium running the compose
# stack in infra/hosted-vm behind Caddy. Only 80 and 443 are public; SSH is IAP-only.

locals {
  hosted_vm           = var.hosted_vm_enabled ? toset(["ge-dev-hosted"]) : toset([])
  hosted_vm_zone      = "${var.region}-b"
  hosted_vm_tag       = "ge-dev-hosted"
  hosted_vm_registry  = "${var.region}-docker.pkg.dev"
  iap_tcp_forwarding  = "35.235.240.0/20"
  runtime_sa_member   = "serviceAccount:${module.ge_database.runtime_service_account}"
  hosted_vm_env_files = var.hosted_vm_enabled ? toset(["control-plane", "web"]) : toset([])
}

resource "google_project_service" "hosted_vm" {
  for_each           = var.hosted_vm_enabled ? toset(["compute.googleapis.com", "secretmanager.googleapis.com"]) : toset([])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# Terraform creates the secrets; the operator adds their versions (env.example).
resource "google_secret_manager_secret" "hosted_vm_env" {
  for_each  = local.hosted_vm_env_files
  secret_id = "ge-hosted-${each.value}-env"
  replication {
    auto {}
  }
  depends_on = [google_project_service.hosted_vm]
}

resource "google_secret_manager_secret_iam_member" "hosted_vm_env" {
  for_each  = google_secret_manager_secret.hosted_vm_env
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.runtime_sa_member
}

resource "google_artifact_registry_repository_iam_member" "hosted_vm_pull" {
  for_each   = local.hosted_vm
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = local.runtime_sa_member
}

# The CAS bucket and its runtime role predate Terraform; the laptop reaches
# them as `ge-poc-storage`, which also signs download URLs.
resource "google_storage_bucket_iam_member" "hosted_vm_cas" {
  for_each = local.hosted_vm
  bucket   = "${var.project_id}-cas"
  role     = "projects/${var.project_id}/roles/gePocCasRuntime"
  member   = local.runtime_sa_member
}

resource "google_service_account_iam_member" "hosted_vm_signs_urls" {
  for_each           = local.hosted_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/ge-poc-storage@${var.project_id}.iam.gserviceaccount.com"
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.runtime_sa_member
}

resource "google_project_iam_member" "hosted_vm_logs" {
  for_each = local.hosted_vm
  project  = var.project_id
  role     = "roles/logging.logWriter"
  member   = local.runtime_sa_member
}

# SSH through IAP with OS Login; the VM runs as the runtime account.
resource "google_project_iam_member" "hosted_vm_operator" {
  for_each = var.hosted_vm_enabled ? toset(["roles/compute.osAdminLogin", "roles/iap.tunnelResourceAccessor"]) : toset([])
  project  = var.project_id
  role     = each.value
  member   = var.operator_impersonator_member
}

resource "google_service_account_iam_member" "hosted_vm_operator_acts_as_runtime" {
  for_each           = local.hosted_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/${module.ge_database.runtime_service_account}"
  role               = "roles/iam.serviceAccountUser"
  member             = var.operator_impersonator_member
}

resource "google_compute_address" "hosted_vm" {
  for_each   = local.hosted_vm
  name       = each.value
  region     = var.region
  depends_on = [google_project_service.hosted_vm]
}

resource "google_compute_firewall" "hosted_vm_web" {
  for_each      = local.hosted_vm
  name          = "${each.value}-web"
  network       = "default"
  direction     = "INGRESS"
  source_ranges = ["0.0.0.0/0"]
  target_tags   = [local.hosted_vm_tag]
  allow {
    protocol = "tcp"
    ports    = ["80", "443"]
  }
}

resource "google_compute_firewall" "hosted_vm_iap_ssh" {
  for_each      = local.hosted_vm
  name          = "${each.value}-iap-ssh"
  network       = "default"
  direction     = "INGRESS"
  source_ranges = [local.iap_tcp_forwarding]
  target_tags   = [local.hosted_vm_tag]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

resource "google_compute_resource_policy" "hosted_vm_snapshots" {
  for_each = local.hosted_vm
  name     = "${each.value}-daily"
  region   = var.region
  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = "08:00"
      }
    }
    retention_policy {
      max_retention_days    = var.hosted_vm_snapshot_retention_days
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
  }
  depends_on = [google_project_service.hosted_vm]
}

# Temporal's database, the file vault of friends' keys, and Caddy's certificates.
resource "google_compute_disk" "hosted_vm_data" {
  for_each = local.hosted_vm
  name     = "${each.value}-data"
  zone     = local.hosted_vm_zone
  type     = "pd-balanced"
  size     = var.hosted_vm_data_disk_gb
  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_disk_resource_policy_attachment" "hosted_vm_data" {
  for_each = local.hosted_vm
  name     = google_compute_resource_policy.hosted_vm_snapshots[each.key].name
  disk     = google_compute_disk.hosted_vm_data[each.key].name
  zone     = local.hosted_vm_zone
}

resource "google_compute_instance" "hosted_vm" {
  for_each     = local.hosted_vm
  name         = each.value
  zone         = local.hosted_vm_zone
  machine_type = var.hosted_vm_machine_type
  tags         = [local.hosted_vm_tag]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.hosted_vm_data[each.key].id
    device_name = "ge-data"
  }

  network_interface {
    network = "default"
    access_config {
      nat_ip = google_compute_address.hosted_vm[each.key].address
    }
  }

  service_account {
    email  = module.ge_database.runtime_service_account
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    ge-hostname            = var.hosted_vm_hostname
    ge-registry-host       = local.hosted_vm_registry
    startup-script         = file("${path.module}/../../hosted-vm/startup.sh")
  }

  allow_stopping_for_update = true
  depends_on = [
    google_secret_manager_secret_iam_member.hosted_vm_env,
    google_artifact_registry_repository_iam_member.hosted_vm_pull,
  ]
}
