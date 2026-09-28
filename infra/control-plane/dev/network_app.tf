# The application VPC (KTD2): the main VM has no external IP, reaches Temporal
# over peering, reaches the internet through Cloud NAT, and admits only IAP SSH.

locals {
  app_network_name = "ge-dev-app"
  app_subnet_cidr  = "10.123.0.0/24"
  app_vm_tag       = "ge-dev-main"
  iap_tcp_source   = "35.235.240.0/20"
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

resource "google_compute_router" "app" {
  name    = local.app_network_name
  project = var.project_id
  region  = var.region
  network = google_compute_network.app.id
}

resource "google_compute_router_nat" "app" {
  name                               = local.app_network_name
  project                            = var.project_id
  region                             = var.region
  router                             = google_compute_router.app.name
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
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
