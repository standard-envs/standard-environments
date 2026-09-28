locals {
  name                = "ge-${var.environment_name}-temporal"
  network_tag         = "ge-${var.environment_name}-temporal"
  iap_source_range    = "35.235.240.0/20"
  database_user       = trimsuffix(google_service_account.server.email, ".gserviceaccount.com")
  tailscale_secret_id = "${local.name}-tailscale-authkey"
  tls_secret_prefix   = "${local.name}-tls"
  # `infra/temporal/tls.sh init` fills these; the VM reads all but the CA key.
  tls_secrets = {
    ca-cert     = true
    ca-key      = false
    server-cert = true
    server-key  = true
  }
  temporal_databases = toset(["temporal", "temporal_visibility"])
  labels = {
    ge-managed = "true"
    ge-env     = var.environment_name
    ge-service = "temporal"
  }
}

resource "google_service_account" "server" {
  account_id   = local.name
  display_name = "GE ${var.environment_name} Temporal server"
}

# Cloud SQL connector and IAM login only; database grants are per database.
resource "google_project_iam_member" "server_roles" {
  for_each = toset([
    "roles/cloudsql.client",
    "roles/cloudsql.instanceUser",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.server.email}"
}

resource "google_sql_database" "temporal" {
  for_each = local.temporal_databases
  name     = each.value
  project  = var.project_id
  instance = var.cloud_sql_instance_name
  charset  = "UTF8"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_sql_user" "server" {
  project         = var.project_id
  name            = local.database_user
  instance        = var.cloud_sql_instance_name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

# The key's value is added by the operator; the VM joins the tailnet once it has one.
resource "google_secret_manager_secret" "tailscale_authkey" {
  project   = var.project_id
  secret_id = local.tailscale_secret_id
  labels    = local.labels

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "server_reads_tailscale_authkey" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.tailscale_authkey.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.server.email}"
}

resource "google_secret_manager_secret" "tls" {
  for_each  = local.tls_secrets
  project   = var.project_id
  secret_id = "${local.tls_secret_prefix}-${each.key}"
  labels    = local.labels

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_iam_member" "server_reads_tls" {
  for_each  = { for name, server_reads in local.tls_secrets : name => server_reads if server_reads }
  project   = var.project_id
  secret_id = google_secret_manager_secret.tls[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.server.email}"
}

resource "google_compute_network" "this" {
  name                    = local.name
  project                 = var.project_id
  auto_create_subnetworks = false
}

resource "google_compute_subnetwork" "this" {
  name                     = local.name
  project                  = var.project_id
  region                   = var.region
  network                  = google_compute_network.this.id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

# Only Google's IAP forwarder may open connections: SSH and the two ports it tunnels.
resource "google_compute_firewall" "allow_iap" {
  name          = "${local.name}-allow-iap"
  project       = var.project_id
  network       = google_compute_network.this.name
  direction     = "INGRESS"
  source_ranges = [local.iap_source_range]
  target_tags   = [local.network_tag]

  allow {
    protocol = "tcp"
    ports    = ["22", "7233", "8080"]
  }
}

# Peered application VPCs reach the frontend only; the deny below covers the rest.
resource "google_compute_firewall" "allow_clients" {
  count         = length(var.allowed_client_cidrs) > 0 ? 1 : 0
  name          = "${local.name}-allow-clients"
  project       = var.project_id
  network       = google_compute_network.this.name
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = var.allowed_client_cidrs
  target_tags   = [local.network_tag]

  allow {
    protocol = "tcp"
    ports    = ["7233"]
  }
}

resource "google_compute_firewall" "deny_ingress" {
  name          = "${local.name}-deny-ingress"
  project       = var.project_id
  network       = google_compute_network.this.name
  direction     = "INGRESS"
  priority      = 65534
  source_ranges = ["0.0.0.0/0"]

  deny {
    protocol = "all"
  }
}

resource "google_compute_instance" "server" {
  name         = local.name
  project      = var.project_id
  zone         = var.zone
  machine_type = var.machine_type
  tags         = [local.network_tag]
  labels       = local.labels

  boot_disk {
    initialize_params {
      image = var.boot_image
      size  = var.boot_disk_gb
      type  = "pd-balanced"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.this.id
    # Egress only (GitHub releases, Tailscale, Cloud SQL); no ingress rule admits it.
    access_config {}
  }

  service_account {
    email  = google_service_account.server.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    enable-oslogin = "TRUE"
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  allow_stopping_for_update = true

  depends_on = [google_project_iam_member.server_roles]
}
