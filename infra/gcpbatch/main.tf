# GCP Batch execution lane for ticket 121. Declares everything the runtime
# consumes by name: network, service accounts, registry, staging bucket, and
# the instance template Batch jobs are created from. VMs are private: no
# external IP, deny-all ingress, egress through Cloud NAT only.

locals {
  name   = "ge-batch"
  labels = { ge-managed = "true", ge-env = var.environment_name }
  apis = [
    "batch.googleapis.com",
    "compute.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "storage.googleapis.com",
    "logging.googleapis.com",
    "iam.googleapis.com",
  ]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}

# ---------------------------------------------------------------- network --

resource "google_compute_network" "vpc" {
  name                    = "${local.name}-vpc"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "subnet" {
  name                     = "${local.name}-subnet"
  region                   = var.region
  network                  = google_compute_network.vpc.id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_router" "router" {
  name    = "${local.name}-router"
  region  = var.region
  network = google_compute_network.vpc.id
}

resource "google_compute_router_nat" "nat" {
  name                               = "${local.name}-nat"
  router                             = google_compute_router.router.name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

resource "google_compute_firewall" "deny_ingress" {
  name      = "${local.name}-deny-ingress"
  network   = google_compute_network.vpc.name
  direction = "INGRESS"
  priority  = 1000
  deny { protocol = "all" }
  source_ranges = ["0.0.0.0/0"]
}

resource "google_compute_firewall" "allow_egress" {
  name      = "${local.name}-allow-egress"
  network   = google_compute_network.vpc.name
  direction = "EGRESS"
  priority  = 1000
  allow { protocol = "all" }
  destination_ranges = ["0.0.0.0/0"]
}

# ------------------------------------------------------- service accounts --

# Identity of the Batch VM. Reads images, reads/writes the staging bucket,
# reads only the secrets the worker binds to it per job (bound at runtime).
resource "google_service_account" "runner" {
  account_id   = "${local.name}-runner"
  display_name = "GE Batch runner VM"
}

resource "google_project_iam_member" "runner_roles" {
  for_each = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/artifactregistry.reader",
    # The storage client bills API calls to the project as quota project.
    "roles/serviceusage.serviceUsageConsumer",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.runner.email}"
}

# Identity of the worker that submits jobs. This is the platform compute
# credential (121: platform-credentialed, never BYOK).
resource "google_service_account" "worker" {
  account_id   = "${local.name}-worker"
  display_name = "GE Batch worker (job submitter)"
}

resource "google_project_iam_member" "worker_roles" {
  for_each = toset([
    "roles/batch.jobsEditor",
    # Metadata/list only; payload access is never granted to the worker.
    "roles/secretmanager.viewer",
    "roles/logging.viewer",
    "roles/serviceusage.serviceUsageConsumer",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.worker.email}"
}

data "google_project" "this" {
  project_id = var.project_id
}

# Create/delete/bind only the per-job secrets the lane mints (`ge-job-<uuid>`).
resource "google_project_iam_member" "worker_job_secrets" {
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "ge-job-secrets-only"
    expression = "resource.name.startsWith(\"projects/${data.google_project.this.number}/secrets/ge-job-\")"
  }
}

# Batch needs the submitter to act as the VM's service account.
resource "google_service_account_iam_member" "worker_uses_runner" {
  service_account_id = google_service_account.runner.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_service_account_key" "worker" {
  service_account_id = google_service_account.worker.name
}

# ------------------------------------------------------------- registry --

resource "google_artifact_registry_repository" "ge" {
  location      = var.region
  repository_id = "ge"
  format        = "DOCKER"
  labels        = local.labels
  docker_config { immutable_tags = true }
  depends_on = [google_project_service.apis]
}

# -------------------------------------------------------------- storage --

resource "google_storage_bucket" "batch" {
  name                        = "${var.project_id}-batch"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  lifecycle_rule {
    condition { age = var.artifact_retention_days }
    action { type = "Delete" }
  }
}

resource "google_storage_bucket_iam_member" "runner_batch_bucket" {
  bucket = google_storage_bucket.batch.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.runner.email}"
}

resource "google_storage_bucket_iam_member" "worker_batch_bucket" {
  bucket = google_storage_bucket.batch.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.worker.email}"
}

# Task bundles live in the pre-existing CAS bucket; the VM reads them by digest.
data "google_storage_bucket" "cas" {
  name = "${var.project_id}-cas"
}

resource "google_storage_bucket_iam_member" "runner_cas_reader" {
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runner.email}"
}

# ---------------------------------------------------- instance template --

data "google_compute_image" "boot" {
  family  = var.boot_image_family
  project = var.boot_image_project
}

resource "google_compute_instance_template" "runner" {
  name_prefix  = "${local.name}-runner-"
  region       = var.region
  machine_type = var.machine_type
  labels       = local.labels

  disk {
    source_image = data.google_compute_image.boot.self_link
    disk_size_gb = var.boot_disk_gb
    disk_type    = "pd-balanced"
    auto_delete  = true
    boot         = true
  }

  # No access_config block => no external IP.
  network_interface {
    network    = google_compute_network.vpc.id
    subnetwork = google_compute_subnetwork.subnet.id
  }

  service_account {
    email  = google_service_account.runner.email
    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  lifecycle { create_before_destroy = true }
}

data "google_compute_image" "dataset" {
  for_each = var.datasets
  family   = each.value.boot_image_family
  project  = coalesce(each.value.boot_image_project, var.project_id)
}

resource "google_compute_instance_template" "dataset" {
  for_each     = var.datasets
  name_prefix  = "${local.name}-runner-${each.key}-"
  region       = var.region
  machine_type = coalesce(each.value.machine_type, var.machine_type)
  labels       = merge(local.labels, { ge-dataset = each.key })

  disk {
    source_image = data.google_compute_image.dataset[each.key].self_link
    disk_size_gb = coalesce(each.value.boot_disk_gb, var.boot_disk_gb)
    disk_type    = "pd-balanced"
    auto_delete  = true
    boot         = true
  }

  network_interface {
    network    = google_compute_network.vpc.id
    subnetwork = google_compute_subnetwork.subnet.id
  }

  service_account {
    email  = google_service_account.runner.email
    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  lifecycle { create_before_destroy = true }
}
