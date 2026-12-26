# One row per rule. Google applies the lowest priority number that matches, and lets out
# whatever no outbound rule names. Its metadata server answers whatever these rules say.

locals {
  vm_range      = google_compute_subnetwork.vms.ip_cidr_range
  gateway_range = google_compute_subnetwork.gateway.ip_cidr_range

  firewall = {
    deny-ingress = {
      direction = "INGRESS", priority = 1000, effect = "deny", protocol = "all", ports = null
      ranges    = ["0.0.0.0/0"], tags = null
    }
    gateway-to-sandbox-ssh = {
      direction = "INGRESS", priority = 900, effect = "allow", protocol = "tcp", ports = ["22"]
      ranges    = [local.gateway_range], tags = ["sandbox"]
    }
    sandbox-to-gateway = {
      direction = "INGRESS", priority = 900, effect = "allow", protocol = "tcp", ports = [tostring(local.gateway_inside_port), tostring(local.gateway_proxy_port)]
      ranges    = [local.vm_range], tags = ["sandbox-gateway"]
    }
    # Google's load balancers and their health checks.
    load-balancer-to-gateway = {
      direction = "INGRESS", priority = 900, effect = "allow", protocol = "tcp", ports = [tostring(local.gateway_outside_port)]
      ranges    = ["130.211.0.0/22", "35.191.0.0/16"], tags = ["sandbox-gateway"]
    }
    # Google IAP, as for the main VM.
    admin-ssh-to-gateway = {
      direction = "INGRESS", priority = 900, effect = "allow", protocol = "tcp", ports = ["22"]
      ranges    = ["35.235.240.0/20"], tags = ["sandbox-gateway"]
    }
    # Mail between servers. Google lifts its own block for some projects, so this is ours.
    deny-port-25 = {
      direction = "EGRESS", priority = 800, effect = "deny", protocol = "tcp", ports = ["25"]
      ranges    = ["0.0.0.0/0"], tags = null
    }
    sandbox-to-gateway-subnet = {
      direction = "EGRESS", priority = 900, effect = "allow", protocol = "all", ports = null
      ranges    = [local.gateway_range], tags = ["sandbox"]
    }
    gateway-only = {
      direction = "EGRESS", priority = 950, effect = "deny", protocol = "all", ports = null
      ranges    = ["0.0.0.0/0"], tags = ["sandbox-gateway-only"]
    }
    private-ranges = {
      direction = "EGRESS", priority = 960, effect = "deny", protocol = "all", ports = null
      ranges    = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"], tags = ["sandbox"]
    }
  }
}

resource "google_compute_firewall" "rule" {
  for_each           = local.firewall
  name               = "se-sandboxes-${each.key}"
  network            = google_compute_network.sandboxes.name
  direction          = each.value.direction
  priority           = each.value.priority
  source_ranges      = each.value.direction == "INGRESS" ? each.value.ranges : null
  destination_ranges = each.value.direction == "EGRESS" ? each.value.ranges : null
  target_tags        = each.value.tags

  dynamic "allow" {
    for_each = each.value.effect == "allow" ? [each.value] : []
    content {
      protocol = allow.value.protocol
      ports    = allow.value.ports
    }
  }

  dynamic "deny" {
    for_each = each.value.effect == "deny" ? [each.value] : []
    content {
      protocol = deny.value.protocol
      ports    = deny.value.ports
    }
  }
}
