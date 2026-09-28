# The main VM (KTD1): production's API, web, worker and identity sync under
# compose, on the app VPC with no external IP; Cloudflare's tunnel is the edge.

locals {
  main_vm            = var.main_vm_enabled ? toset(["ge-dev-main"]) : toset([])
  main_vm_zone       = "${var.region}-b"
  main_vm_registry   = "${var.region}-docker.pkg.dev"
  runtime_sa_member  = "serviceAccount:${module.ge_database.runtime_service_account}"
  main_vm_env_files  = var.main_vm_enabled ? toset(["control-plane", "web"]) : toset([])
  temporal_clients   = var.main_vm_enabled ? toset(["main-api", "main-worker"]) : toset([])
  temporal_tls_parts = toset(["cert", "key"])
  # Each client's certificate and key (KTD3); `tls.sh client-secret` fills them.
  temporal_client_secrets = {
    for pair in setproduct(local.temporal_clients, local.temporal_tls_parts) :
    "${pair[0]}-${pair[1]}" => "${module.temporal_server.tls_secret_prefix}-client-${pair[0]}-${pair[1]}"
  }
}

resource "google_project_service" "main_vm" {
  for_each           = toset(["compute.googleapis.com", "secretmanager.googleapis.com", "monitoring.googleapis.com"])
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# Terraform creates the secrets; the operator adds their versions (env.example).
resource "google_secret_manager_secret" "main_vm_env" {
  for_each  = local.main_vm_env_files
  secret_id = "ge-main-${each.value}-env"
  replication {
    auto {}
  }
  depends_on = [google_project_service.main_vm]
}

resource "google_secret_manager_secret" "main_vm_tunnel_token" {
  for_each  = local.main_vm
  secret_id = "ge-main-cloudflared-token"
  replication {
    auto {}
  }
  depends_on = [google_project_service.main_vm]
}

resource "google_secret_manager_secret" "temporal_client" {
  for_each  = local.temporal_client_secrets
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.main_vm]
}

resource "google_secret_manager_secret_iam_member" "main_vm_reads" {
  for_each = merge(
    { for name, secret in google_secret_manager_secret.main_vm_env : "env-${name}" => secret.id },
    { for name, secret in google_secret_manager_secret.main_vm_tunnel_token : "tunnel" => secret.id },
    { for name, secret in google_secret_manager_secret.temporal_client : "temporal-${name}" => secret.id },
    var.main_vm_enabled ? { temporal-ca = "projects/${var.project_id}/secrets/${module.temporal_server.tls_secret_prefix}-ca-cert" } : {},
  )
  secret_id = each.value
  role      = "roles/secretmanager.secretAccessor"
  member    = local.runtime_sa_member
}

resource "google_artifact_registry_repository_iam_member" "main_vm_pull" {
  for_each   = local.main_vm
  location   = var.region
  repository = "ge"
  role       = "roles/artifactregistry.reader"
  member     = local.runtime_sa_member
}

# The CAS bucket and its runtime role predate Terraform; the laptop reaches
# them as `ge-poc-storage`, which also signs download URLs.
resource "google_storage_bucket_iam_member" "main_vm_cas" {
  for_each = local.main_vm
  bucket   = "${var.project_id}-cas"
  role     = "projects/${var.project_id}/roles/gePocCasRuntime"
  member   = local.runtime_sa_member
}

resource "google_service_account_iam_member" "main_vm_signs_urls" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/ge-poc-storage@${var.project_id}.iam.gserviceaccount.com"
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.runtime_sa_member
}

resource "google_project_iam_member" "main_vm_logs" {
  for_each = local.main_vm
  project  = var.project_id
  role     = "roles/logging.logWriter"
  member   = local.runtime_sa_member
}

# SSH through IAP with OS Login; the VM runs as the runtime account.
resource "google_project_iam_member" "main_vm_operator" {
  for_each = var.main_vm_enabled ? toset(["roles/compute.osAdminLogin", "roles/iap.tunnelResourceAccessor"]) : toset([])
  project  = var.project_id
  role     = each.value
  member   = var.operator_impersonator_member
}

resource "google_service_account_iam_member" "main_vm_operator_acts_as_runtime" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/${module.ge_database.runtime_service_account}"
  role               = "roles/iam.serviceAccountUser"
  member             = var.operator_impersonator_member
}

# Scratch only: the work dir and bundle cache. Durable state is in GCS and Cloud SQL.
resource "google_compute_disk" "main_vm_scratch" {
  for_each = local.main_vm
  name     = "${each.value}-scratch"
  zone     = local.main_vm_zone
  type     = "pd-balanced"
  size     = var.main_vm_scratch_disk_gb
}

resource "google_compute_instance" "main_vm" {
  for_each     = local.main_vm
  name         = each.value
  zone         = local.main_vm_zone
  machine_type = var.main_vm_machine_type
  tags         = [local.app_vm_tag]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = 20
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.main_vm_scratch[each.key].id
    device_name = "ge-data"
  }

  # No access_config: no external IP. Egress is Cloud NAT, ingress IAP only.
  network_interface {
    subnetwork = google_compute_subnetwork.app.id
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
    enable-oslogin          = "TRUE"
    block-project-ssh-keys  = "TRUE"
    enable-guest-attributes = "TRUE"
    ge-registry-host        = local.main_vm_registry
    ge-cloud-sql-instance   = module.ge_database.instance_connection_name
    ge-temporal-endpoint    = "${module.temporal_server.internal_ip}:7233"
    ge-temporal-tls-prefix  = module.temporal_server.tls_secret_prefix
    # startup.sh fixes these at boot; a release reads only ge-release (review #1).
    ge-compose        = file("${path.module}/../../main-vm/compose.yaml")
    ge-release-script = file("${path.module}/../../main-vm/ge-release.sh")
    startup-script    = file("${path.module}/../../main-vm/startup.sh")
  }

  lifecycle {
    # The deploy workflow owns `ge-release`; a plan must never roll it back.
    ignore_changes = [metadata["ge-release"]]
  }

  allow_stopping_for_update = true
  depends_on = [
    google_secret_manager_secret_iam_member.main_vm_reads,
    google_artifact_registry_repository_iam_member.main_vm_pull,
    google_compute_router_nat.app,
  ]
}

# Development sizing leaves room for about 300 sessions; warn before the cap.
resource "google_monitoring_alert_policy" "cloud_sql_connections" {
  for_each     = local.main_vm
  display_name = "ge-dev-pg connections above 300"
  combiner     = "OR"
  conditions {
    display_name = "num_backends > 300"
    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${module.ge_database.instance_name}\" AND metric.type = \"cloudsql.googleapis.com/database/postgresql/num_backends\""
      comparison      = "COMPARISON_GT"
      threshold_value = 300
      duration        = "300s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }
  depends_on = [google_project_service.main_vm]
}
