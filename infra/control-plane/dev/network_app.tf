# The application VPC (KTD2): the main VM reaches Temporal over peering, egresses from its
# own reserved address (main_vm.tf), and admits only IAP SSH.

locals {
  app_network_name = "ge-dev-app"
  app_subnet_cidr  = "10.123.0.0/24"
  # Clear of the app (10.123), Temporal (10.122) and batch (10.121) ranges.
  sql_private_range = "10.124.0.0"
  app_vm_tag        = "ge-dev-main"
  iap_tcp_source    = "35.235.240.0/20"
}

resource "google_compute_network" "app" {
  name                    = local.app_network_name
  project                 = var.project_id
  auto_create_subnetworks = false
  depends_on              = [google_project_service.required]
}

resource "google_compute_subnetwork" "app" {
  name                     = local.app_network_name
  project                  = var.project_id
  region                   = var.region
  network                  = google_compute_network.app.id
  ip_cidr_range            = local.app_subnet_cidr
  private_ip_google_access = true
}

# Private services access: ge-dev-pg takes an address in this range, so the main VM and Zero
# reach it inside Google, where same-region traffic is free (the public address bills as internet).
resource "google_compute_global_address" "sql_private_range" {
  name          = "${local.app_network_name}-sql"
  project       = var.project_id
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  address       = local.sql_private_range
  prefix_length = 20
  network       = google_compute_network.app.id
}

resource "google_service_networking_connection" "app" {
  network                 = google_compute_network.app.id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_private_range.name]
  depends_on              = [google_project_service.required]
}

resource "google_compute_network_peering" "app_to_temporal" {
  name         = "${local.app_network_name}-to-temporal"
  network      = google_compute_network.app.self_link
  peer_network = module.temporal_server.network_self_link
}

resource "google_compute_network_peering" "temporal_to_app" {
  name         = "temporal-to-${local.app_network_name}"
  network      = module.temporal_server.network_self_link
  peer_network = google_compute_network.app.self_link
  depends_on   = [google_compute_network_peering.app_to_temporal]
}

resource "google_compute_firewall" "app_iap_ssh" {
  name          = "${local.app_network_name}-iap-ssh"
  project       = var.project_id
  network       = google_compute_network.app.name
  direction     = "INGRESS"
  source_ranges = [local.iap_tcp_source]
  target_tags   = [local.app_vm_tag]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}
