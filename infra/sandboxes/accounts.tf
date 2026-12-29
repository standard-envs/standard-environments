# Two accounts, neither ever attached to a sandbox VM. The API acts as the launcher; the
# gateway machine runs as the gateway.

# ------------------------------------------------------------- launcher --

resource "google_service_account" "launcher" {
  account_id   = "se-sandbox-launcher"
  display_name = "Sandbox launcher"
  depends_on   = [google_project_service.apis]
}

# Minting its tokens also lets them sign URLs as it.
resource "google_service_account_iam_member" "launcher_token_creators" {
  for_each           = setunion([local.api_member], var.launcher_token_creators)
  service_account_id = google_service_account.launcher.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

locals {
  launcher_member = "serviceAccount:${google_service_account.launcher.email}"
  gateway_member  = "serviceAccount:${google_service_account.gateway.email}"

  # No role here lets the launcher act as an account, which Google requires before it puts
  # an identity on a VM, and none holds compute.instances.setServiceAccount.
  launcher_roles = {
    read = {
      id    = "seSandboxLauncherRead"
      title = "Sandbox launcher: read"
      permissions = [
        "compute.disks.get",
        "compute.globalOperations.get",
        "compute.images.get",
        "compute.images.getFromFamily",
        "compute.images.list",
        "compute.images.useReadOnly",
        "compute.instances.get",
        "compute.instances.list",
        "compute.zoneOperations.get",
        "monitoring.timeSeries.list",
      ]
    }
    # Review (pre-push): no start right is missing, because a builder VM is stopped to save its
    # disk as an image (STA-1155) and STA-1186 added suspend and resume. Open: whether a disk set
    # to go with its VM needs compute.disks.delete. Google's pages do not say, and STA-1159's
    # proof decides.
    write = {
      id    = "seSandboxLauncherWrite"
      title = "Sandbox launcher: write its own names"
      permissions = [
        "compute.disks.create",
        "compute.disks.use",
        "compute.disks.useReadOnly",
        "compute.images.create",
        "compute.images.delete",
        "compute.instances.attachDisk",
        "compute.instances.create",
        "compute.instances.delete",
        "compute.instances.getGuestAttributes",
        "compute.instances.resume",
        "compute.instances.setLabels",
        "compute.instances.setMetadata",
        "compute.instances.setTags",
        "compute.instances.stop",
        "compute.instances.suspend",
      ]
    }
    network = {
      id          = "seSandboxLauncherNetwork"
      title       = "Sandbox VM subnet access"
      permissions = ["compute.subnetworks.use", "compute.subnetworks.useExternalIp"]
    }
  }

  # These names hold the project id, never its number. A name of another shape extracts
  # to an empty string, which starts with nothing.
  own_names = join(" || ", [
    for type, path in { Disk = "disks", Image = "images", Instance = "instances" } :
    "(resource.type == \"compute.googleapis.com/${type}\" && resource.name.extract(\"/${path}/{name}\").startsWith(\"se-sbx-\"))"
  ])
}

resource "google_project_iam_custom_role" "launcher" {
  for_each    = local.launcher_roles
  role_id     = each.value.id
  title       = each.value.title
  permissions = each.value.permissions
  depends_on  = [google_project_service.apis]
}

resource "google_project_iam_member" "launcher_reads" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.launcher["read"].id
  member  = local.launcher_member
}

resource "google_project_iam_member" "launcher_writes" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.launcher["write"].id
  member  = local.launcher_member
  condition {
    title      = "se-sbx-names-only"
    expression = local.own_names
  }
}

resource "google_compute_subnetwork_iam_member" "launcher_network" {
  region     = var.region
  subnetwork = google_compute_subnetwork.vms.name
  role       = google_project_iam_custom_role.launcher["network"].id
  member     = local.launcher_member
}

# -------------------------------------------------------------- gateway --

# It faces the internet: these two roles, its image repository (registry.tf) and one
# secret reader grant for the proxy CA, with no compute, storage, KMS or database role.
resource "google_service_account" "gateway" {
  account_id   = "se-sandbox-gateway"
  display_name = "Sandbox gateway VM"
  depends_on   = [google_project_service.apis]
}

resource "google_project_iam_member" "gateway" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])
  project  = var.sandbox_project_id
  role     = each.value
  member   = local.gateway_member
}

# The proxy's certificate authority lives in the app project with the signing key;
# the owner adds its one version by hand (README) and Terraform keeps none.
resource "google_secret_manager_secret" "proxy_ca" {
  project   = var.project_id
  secret_id = "ge-sandbox-proxy-ca"
  labels    = local.labels

  replication {
    auto {}
  }

  # A lost key breaks HTTPS in every running sandbox.
  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "gateway_proxy_ca" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.proxy_ca.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.gateway_member
}

# ------------------------------------------------------ gateway deployer --

locals {
  deployer_member = "serviceAccount:${var.deployer_account}"
  gateway_names = join(" || ", [
    for type, path in { Disk = "disks", Instance = "instances" } :
    "(resource.type == \"compute.googleapis.com/${type}\" && resource.name.extract(\"/${path}/{name}\").startsWith(\"se-gateway-\"))"
  ])
  gateway_deployer_roles = var.gateway_enabled ? {
    read = {
      id    = "seSandboxGatewayRead"
      title = "Sandbox gateway deployer: read and manage group membership"
      # Review note (PR 4749, rows 4 & 12): InstanceGroup supports neither resource.name
      # conditions nor resource-level IAM (compute.instanceGroups.setIamPolicy does not
      # exist; cloud.google.com/iam/docs/conditions-resource-attributes#resource-type),
      # so these three group permissions stay project-wide.
      permissions = [
        "compute.globalOperations.get",
        "compute.instanceGroups.get",
        "compute.instanceGroups.update",
        "compute.instanceGroups.use",
        "compute.instanceTemplates.list",
        "compute.instances.get",
        "compute.instances.list",
        "compute.projects.get",
        "compute.zoneOperations.get",
      ]
    }
    write = {
      id    = "seSandboxGatewayWrite"
      title = "Sandbox gateway deployer: write se-gateway- resources"
      permissions = [
        "compute.disks.create",
        "compute.disks.delete",
        "compute.disks.use",
        "compute.instances.create",
        "compute.instances.delete",
        # The rollout binds OS Admin Login on the new gateway VM. A project grant
        # would also cover the main VM when both use the same project.
        "compute.instances.getIamPolicy",
        "compute.instances.setIamPolicy",
        "compute.instances.setLabels",
        "compute.instances.setMetadata",
        "compute.instances.setServiceAccount",
        "compute.instances.setTags",
        "compute.instances.use",
      ]
    }
    template = {
      id          = "seSandboxGatewayTemplate"
      title       = "Sandbox gateway deployer: read and use template"
      permissions = ["compute.instanceTemplates.get", "compute.instanceTemplates.useReadOnly"]
    }
    network = {
      id          = "seSandboxGatewayNetwork"
      title       = "Sandbox gateway deployer: use the gateway subnet"
      permissions = ["compute.subnetworks.use", "compute.subnetworks.useExternalIp"]
    }
    dns = {
      id    = "seSandboxGatewayDns"
      title = "Sandbox gateway deployer: update private gateway record"
      permissions = [
        "dns.changes.create",
        "dns.changes.get",
        "dns.managedZones.get",
        "dns.resourceRecordSets.get",
        "dns.resourceRecordSets.list",
        "dns.resourceRecordSets.update",
      ]
    }
  } : {}
}

resource "google_project_iam_custom_role" "gateway_deployer" {
  for_each    = local.gateway_deployer_roles
  role_id     = each.value.id
  title       = each.value.title
  permissions = each.value.permissions
  depends_on  = [google_project_service.apis]
}

resource "google_project_iam_member" "deployer_gateway_reads" {
  for_each = local.gateway_toggle
  project  = var.sandbox_project_id
  role     = google_project_iam_custom_role.gateway_deployer["read"].id
  member   = local.deployer_member
}

resource "google_project_iam_member" "deployer_gateway_writes" {
  for_each = local.gateway_toggle
  project  = var.sandbox_project_id
  role     = google_project_iam_custom_role.gateway_deployer["write"].id
  member   = local.deployer_member
  condition {
    title      = "se-gateway-names-only"
    expression = local.gateway_names
  }
}

resource "google_compute_instance_template_iam_member" "deployer_gateway_template" {
  for_each = local.gateway_toggle
  project  = var.sandbox_project_id
  name     = google_compute_instance_template.gateway[each.key].name
  role     = google_project_iam_custom_role.gateway_deployer["template"].id
  member   = local.deployer_member
}

resource "google_compute_subnetwork_iam_member" "deployer_gateway_network" {
  for_each   = local.gateway_toggle
  region     = var.region
  subnetwork = google_compute_subnetwork.gateway.name
  role       = google_project_iam_custom_role.gateway_deployer["network"].id
  member     = local.deployer_member
}

resource "google_dns_managed_zone_iam_member" "deployer_gateway_dns" {
  for_each     = local.gateway_toggle
  project      = var.sandbox_project_id
  managed_zone = google_dns_managed_zone.sandboxes_internal[each.key].name
  role         = google_project_iam_custom_role.gateway_deployer["dns"].id
  member       = local.deployer_member
}

resource "google_service_account_iam_member" "deployer_acts_as_gateway" {
  for_each           = local.gateway_toggle
  service_account_id = google_service_account.gateway.name
  role               = "roles/iam.serviceAccountUser"
  member             = local.deployer_member
}

# IAP does not support resource.name. The admin-ssh-to-gateway firewall rule
# admits IAP SSH only to the sandbox-gateway tag on this network.
resource "google_project_iam_member" "deployer_gateway_iap" {
  for_each = local.gateway_toggle
  project  = var.sandbox_project_id
  role     = "roles/iap.tunnelResourceAccessor"
  member   = local.deployer_member
  condition {
    title      = "se-gateway-iap-only"
    expression = "resource.type == \"iap.googleapis.com/TunnelInstance\" && destination.port == 22"
  }
}

# ------------------------------------------------------------ host bake --

locals {
  baker_member = "serviceAccount:${var.baker_account}"
  bake_names = join(" || ", [
    for type, scope in {
      Disk     = { path = "disks", prefix = "se-sbx-bake-" }
      Image    = { path = "images", prefix = "sandbox-base-auto-" }
      Instance = { path = "instances", prefix = "se-sbx-bake-" }
    } : "(resource.type == \"compute.googleapis.com/${type}\" && resource.name.extract(\"/${scope.path}/{name}\").startsWith(\"${scope.prefix}\"))"
  ])
  bake_deployer_roles = {
    read = {
      id    = "seSandboxHostBakeRead"
      title = "Sandbox host bake: read the image family and operations"
      permissions = [
        "compute.globalOperations.get",
        "compute.images.getFromFamily",
        "compute.zoneOperations.get",
      ]
    }
    named = {
      id    = "seSandboxHostBakeNamed"
      title = "Sandbox host bake: manage bake resources"
      permissions = [
        "compute.disks.create",
        "compute.disks.delete",
        "compute.disks.use",
        "compute.disks.useReadOnly",
        "compute.images.create",
        "compute.images.get",
        "compute.images.update",
        "compute.instances.create",
        "compute.instances.delete",
        "compute.instances.get",
        "compute.instances.getGuestAttributes",
        "compute.instances.setLabels",
        "compute.instances.setMetadata",
        "compute.instances.setTags",
        "compute.instances.stop",
      ]
    }
  }
}

resource "google_project_iam_custom_role" "bake_deployer" {
  for_each    = local.bake_deployer_roles
  project     = var.sandbox_project_id
  role_id     = each.value.id
  title       = each.value.title
  permissions = each.value.permissions
  depends_on  = [google_project_service.apis]
}

resource "google_project_iam_member" "deployer_bake_reads" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.bake_deployer["read"].id
  member  = local.deployer_member
}

resource "google_project_iam_member" "baker_reads" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.bake_deployer["read"].id
  member  = local.baker_member
}

resource "google_project_iam_member" "deployer_bake_named" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.bake_deployer["named"].id
  member  = local.deployer_member
  condition {
    title      = "sandbox-host-bake-names-only"
    expression = local.bake_names
  }
}

resource "google_project_iam_member" "baker_named" {
  project = var.sandbox_project_id
  role    = google_project_iam_custom_role.bake_deployer["named"].id
  member  = local.baker_member
  condition {
    title      = "sandbox-host-bake-names-only"
    expression = local.bake_names
  }
}

resource "google_compute_subnetwork_iam_member" "deployer_bake_network" {
  region     = var.region
  subnetwork = google_compute_subnetwork.vms.name
  role       = google_project_iam_custom_role.launcher["network"].id
  member     = local.deployer_member
}

resource "google_compute_subnetwork_iam_member" "baker_network" {
  region     = var.region
  subnetwork = google_compute_subnetwork.vms.name
  role       = google_project_iam_custom_role.launcher["network"].id
  member     = local.baker_member
}

resource "google_project_iam_custom_role" "bake_sign_urls" {
  project     = var.project_id
  role_id     = "seSandboxHostBakeSignUrls"
  title       = "Sandbox host bake: sign recipe URLs"
  permissions = ["iam.serviceAccounts.signBlob"]
  depends_on  = [google_project_service.apis]
}

resource "google_service_account_iam_member" "deployer_bake_signs_urls" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${var.deployer_account}"
  role               = google_project_iam_custom_role.bake_sign_urls.id
  member             = local.deployer_member
}

resource "google_service_account_iam_member" "baker_signs_urls" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${var.baker_account}"
  role               = google_project_iam_custom_role.bake_sign_urls.id
  member             = local.baker_member
}
