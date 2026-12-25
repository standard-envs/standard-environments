# Sandbox gateway infrastructure: instance template, unmanaged group(s), external
# HTTPS load balancer, managed certificate and private DNS record.
locals {
  gateway_toggle = var.gateway_enabled ? toset(["enabled"]) : toset([])
  gateway_zones  = var.gateway_enabled ? toset(var.gateway_zones) : toset([])
}

resource "google_compute_instance_template" "gateway" {
  for_each     = local.gateway_toggle
  name_prefix  = "se-gateway-"
  machine_type = "e2-standard-2"
  tags         = ["sandbox-gateway"]
  labels       = local.labels

  disk {
    source_image = "debian-cloud/debian-12"
    disk_type    = "pd-balanced"
    disk_size_gb = 20
    auto_delete  = true
    boot         = true
  }

  network_interface {
    subnetwork = google_compute_subnetwork.gateway.id
    access_config {}
  }

  service_account {
    email  = google_service_account.gateway.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin          = "TRUE"
    block-project-ssh-keys  = "TRUE"
    se-gateway-audience     = var.gateway_audience
    se-gateway-outside-port = tostring(var.gateway_outside_port)
    se-gateway-inside-port  = tostring(var.gateway_inside_port)
    startup-script          = file("${path.module}/gateway-startup.sh")
  }

  lifecycle {
    create_before_destroy = true
    precondition {
      condition     = trimspace(var.gateway_domain) != "" && trimspace(var.gateway_audience) != ""
      error_message = "gateway_domain and gateway_audience must be set when gateway_enabled is true."
    }
  }

  depends_on = [google_project_service.apis]
}

# One unmanaged group per zone so a second zone can be added without renaming.
resource "google_compute_instance_group" "gateway" {
  for_each = local.gateway_zones
  name     = "se-gateway-${each.key}"
  zone     = each.key
  network  = google_compute_network.sandboxes.id

  named_port {
    name = "outside"
    port = var.gateway_outside_port
  }

  lifecycle {
    ignore_changes = [instances]
    precondition {
      condition     = startswith(each.key, "${var.region}-")
      error_message = "Every zone in gateway_zones must belong to var.region."
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_compute_health_check" "gateway" {
  for_each = local.gateway_toggle
  name     = "se-gateway-health"

  http_health_check {
    port         = var.gateway_outside_port
    request_path = "/healthz"
  }

  depends_on = [google_project_service.apis]
}

resource "google_compute_backend_service" "gateway" {
  for_each              = local.gateway_toggle
  name                  = "se-gateway-backend"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTP"
  port_name             = "outside"
  # Keep open terminals alive up to the load balancer's 24-hour websocket limit.
  timeout_sec   = 86400
  health_checks = [google_compute_health_check.gateway[each.key].id]

  dynamic "backend" {
    for_each = google_compute_instance_group.gateway
    content {
      group = backend.value.id
    }
  }
}

resource "google_compute_global_address" "gateway" {
  for_each   = local.gateway_toggle
  name       = "se-gateway-public-ip"
  depends_on = [google_project_service.apis]
}

resource "google_certificate_manager_certificate" "gateway" {
  for_each = local.gateway_toggle
  name     = "se-gateway-cert"
  scope    = "DEFAULT"
  labels   = local.labels

  managed {
    domains = [var.gateway_domain]
  }

  depends_on = [google_project_service.apis]
}

resource "google_certificate_manager_certificate_map" "gateway" {
  for_each   = local.gateway_toggle
  name       = "se-gateway-cert-map"
  labels     = local.labels
  depends_on = [google_project_service.apis]
}

resource "google_certificate_manager_certificate_map_entry" "gateway" {
  for_each     = local.gateway_toggle
  name         = "se-gateway-primary"
  map          = google_certificate_manager_certificate_map.gateway[each.key].name
  hostname     = var.gateway_domain
  certificates = [google_certificate_manager_certificate.gateway[each.key].id]
  labels       = local.labels
}

resource "google_compute_url_map" "gateway" {
  for_each        = local.gateway_toggle
  name            = "se-gateway-url-map"
  default_service = google_compute_backend_service.gateway[each.key].id
}

resource "google_compute_target_https_proxy" "gateway" {
  for_each        = local.gateway_toggle
  name            = "se-gateway-https-proxy"
  url_map         = google_compute_url_map.gateway[each.key].id
  certificate_map = "//certificatemanager.googleapis.com/${google_certificate_manager_certificate_map.gateway[each.key].id}"
}

resource "google_compute_global_forwarding_rule" "gateway" {
  for_each              = local.gateway_toggle
  name                  = "se-gateway-https"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.gateway[each.key].id
  ip_protocol           = "TCP"
  port_range            = "443"
  target                = google_compute_target_https_proxy.gateway[each.key].id
}

resource "google_dns_managed_zone" "sandboxes_internal" {
  for_each   = local.gateway_toggle
  name       = "se-sandboxes-internal"
  dns_name   = "se-sandboxes.internal."
  visibility = "private"
  labels     = local.labels

  private_visibility_config {
    networks {
      network_url = google_compute_network.sandboxes.id
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_dns_record_set" "gateway" {
  for_each     = local.gateway_toggle
  name         = "gateway.se-sandboxes.internal."
  managed_zone = google_dns_managed_zone.sandboxes_internal[each.key].name
  type         = "A"
  ttl          = 30
  rrdatas      = [var.gateway_internal_seed_ip]

  lifecycle {
    ignore_changes = [rrdatas]
  }
}
