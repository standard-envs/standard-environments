# No peering and no NAT: a VM leaves by its own address, and no other network of ours is
# reachable from here. 10.125 is clear of batch (10.121), Temporal, the app and Cloud SQL (10.124).

resource "google_compute_network" "sandboxes" {
  name                    = "se-sandboxes"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

# IPv4 only on both, because the firewall table has no IPv6 rule.
resource "google_compute_subnetwork" "vms" {
  name          = "se-sandboxes-vms"
  region        = var.region
  network       = google_compute_network.sandboxes.id
  ip_cidr_range = "10.125.0.0/20"
  stack_type    = "IPV4_ONLY"
}

resource "google_compute_subnetwork" "gateway" {
  name                     = "se-sandboxes-gateway"
  region                   = var.region
  network                  = google_compute_network.sandboxes.id
  ip_cidr_range            = "10.125.16.0/24"
  stack_type               = "IPV4_ONLY"
  private_ip_google_access = true
}
