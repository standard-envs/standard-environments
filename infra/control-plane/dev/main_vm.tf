# The main VM (KTD1): production's API, web, worker and identity sync under
# compose, on the app VPC egressing from one reserved address; Cloudflare's tunnel is the edge.

locals {
  main_vm           = var.main_vm_enabled ? toset(["ge-dev-main"]) : toset([])
  main_vm_zone      = "${var.region}-b"
  main_vm_registry  = "${var.region}-docker.pkg.dev"
  runtime_sa_member = "serviceAccount:${module.ge_database.runtime_service_account}"
  main_vm_env_files = var.main_vm_enabled ? toset(["control-plane", "web"]) : toset([])
  temporal_clients  = var.main_vm_enabled ? toset(["main-api", "main-worker"]) : toset([])
  # Each client's certificate and key in one secret (KTD3); `tls.sh client-secret` fills it.
  temporal_client_secrets = {
    for client in local.temporal_clients :
    client => "${module.temporal_server.tls_secret_prefix}-client-${client}"
  }
  # Review finding invalid (derive the key from this root's event_deployments): that list is this
  # stack's pull subscriptions (plugin_run.tf:125), and the sandboxes root keys its outputs by its own
  # list (infra/sandboxes/events.tf:21). one() would fail once a stack pulls two deployments.

  # The deployment both subscription lookups below read; renamed in the sandboxes root, they stay
  # unset without an error, like any output that root has not applied.
  sandbox_deployment = "prod"
  # Leave unset or empty outputs out of VM metadata so containers see them as absent.
  sandbox_metadata = {
    for key, value in {
      ge-sandbox-project          = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_project_id, "")
      ge-sandbox-subnetwork       = try(data.terraform_remote_state.sandboxes[0].outputs.vms_subnetwork, "")
      ge-sandbox-launcher-account = try(data.terraform_remote_state.sandboxes[0].outputs.launcher_account, "")
      ge-sandbox-gateway-account  = try(data.terraform_remote_state.sandboxes[0].outputs.gateway_account, "")
      ge-sandbox-outputs-bucket   = try(data.terraform_remote_state.sandboxes[0].outputs.outputs_bucket, "")
      ge-sandbox-vault-bucket     = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_secrets_bucket, "")
      ge-sandbox-ssh-ca-key       = try(data.terraform_remote_state.sandboxes[0].outputs.ssh_ca_key_version, "")
      ge-sandbox-environment      = try(data.terraform_remote_state.sandboxes[0].outputs.environment_name, "")
      ge-sandbox-gateway-domain   = try(data.terraform_remote_state.sandboxes[0].outputs.gateway_domain, "")
      ge-sandbox-gateway-audience = try(data.terraform_remote_state.sandboxes[0].outputs.gateway_audience, "")
      ge-sandbox-gateway-address  = try(data.terraform_remote_state.sandboxes[0].outputs.gateway_internal_address, "")

      ge-sandbox-events-subscription      = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_events_subscriptions[local.sandbox_deployment], "")
      ge-sandbox-build-logs-subscription  = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_build_log_subscriptions[local.sandbox_deployment], "")
      ge-sandbox-bake-events-subscription = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_bake_events_subscription, "")
      ge-sandbox-bake-job                 = try(google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].name, "")
      ge-sandbox-bake-region              = try(google_cloud_run_v2_job.sandbox_bake["ge-dev-main"].location, "")
    } : key => value if value != null && value != ""
  }
}

data "terraform_remote_state" "sandboxes" {
  count   = var.sandbox_settings_enabled ? 1 : 0
  backend = "gcs"
  config = {
    bucket = "${var.project_id}-tfstate"
    prefix = "sandboxes"
  }
}

# Terraform creates the secrets; the operator adds their versions (env.example).
resource "google_secret_manager_secret" "main_vm_env" {
  for_each  = local.main_vm_env_files
  secret_id = "ge-main-${each.value}-env"
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret" "main_vm_tunnel_token" {
  for_each  = local.main_vm
  secret_id = "ge-main-cloudflared-token"
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret" "temporal_client" {
  for_each  = local.temporal_client_secrets
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

# Versions are uploaded outside Terraform so private PEMs never enter state.
resource "google_secret_manager_secret" "runner_trust" {
  for_each = toset([
    "ge-main-runner-publication-public", "ge-main-runner-admission-private",
    "ge-runner-publication-private", "ge-runner-admission-public",
  ])
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.required]
}

resource "google_secret_manager_secret_iam_member" "main_vm_reads" {
  for_each = merge(
    { for name, secret in google_secret_manager_secret.main_vm_env : "env-${name}" => secret.id },
    { for name, secret in google_secret_manager_secret.main_vm_tunnel_token : "tunnel" => secret.id },
    { for name, secret in google_secret_manager_secret.temporal_client : "temporal-${name}" => secret.id },
    { for name in ["ge-main-runner-publication-public", "ge-main-runner-admission-private"] :
      "runner-${name}" => google_secret_manager_secret.runner_trust[name].id if var.main_vm_enabled
    },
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

# Uploads delete their `staging/` copy once the digest key is published, and only there;
# the laptop's account uploads with or without the VM, so it skips the switch.
resource "google_storage_bucket_iam_member" "cas_staging_delete" {
  for_each = merge(
    { for name in local.main_vm : "runtime" => local.runtime_sa_member },
    { poc-storage = "serviceAccount:ge-poc-storage@${var.project_id}.iam.gserviceaccount.com" },
    { for name, member in local.developer_members : "developer-${name}" => member },
  )
  bucket = "${var.project_id}-cas"
  role   = "roles/storage.objectUser"
  member = each.value
  condition {
    title      = "cas-staging-delete"
    expression = "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/staging/\")"
  }
}

# API confirmation deletes named plugin-run objects using the VM's ADC identity.
resource "google_project_iam_custom_role" "plugin_run_api_cleanup" {
  project     = var.project_id
  role_id     = "gePluginRunApiCleanup"
  title       = "GE API plugin run cleanup"
  permissions = ["storage.objects.delete"]
}

resource "google_storage_bucket_iam_member" "main_vm_plugin_run_cleanup" {
  for_each = merge(
    { for name in local.main_vm : name => local.runtime_sa_member },
    { for name, member in local.developer_members : "developer-${name}" => member },
  )
  bucket = "${var.project_id}-cas"
  role   = google_project_iam_custom_role.plugin_run_api_cleanup.id
  member = each.value
  condition {
    title      = "api-plugin-run-cleanup"
    expression = "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/plugin-runs/\")"
  }
}

resource "google_service_account_iam_member" "main_vm_signs_urls" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/ge-poc-storage@${var.project_id}.iam.gserviceaccount.com"
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.runtime_sa_member
}

# OQ4 (2026-10-02): the worker submits Batch jobs as ge-batch-worker by impersonating
# it from the runtime account, so the worker's key is gone.
resource "google_service_account_iam_member" "main_vm_acts_as_batch_worker" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/ge-batch-worker@${var.project_id}.iam.gserviceaccount.com"
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.runtime_sa_member
}

resource "google_project_iam_member" "main_vm_logs" {
  for_each = local.main_vm
  project  = var.project_id
  role     = "roles/logging.logWriter"
  member   = local.runtime_sa_member
}

# The storage adapter bills its calls to the project (quota_project_id).
resource "google_project_iam_member" "main_vm_quota" {
  for_each = local.main_vm
  project  = var.project_id
  role     = "roles/serviceusage.serviceUsageConsumer"
  member   = local.runtime_sa_member
}

# The billing sync runs its export queries as the runtime account (KTD8).
resource "google_project_iam_member" "main_vm_bigquery_jobs" {
  for_each = local.main_vm
  project  = var.project_id
  role     = "roles/bigquery.jobUser"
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

# One fixed egress address (ADR-0011, 2026-10-02): it replaced Cloud NAT and is the VM's
# only way out. A static address costs about what the Cloud NAT IP did.
resource "google_compute_address" "main_vm_egress" {
  for_each     = local.main_vm
  name         = "${each.key}-egress"
  project      = var.project_id
  region       = var.region
  address_type = "EXTERNAL"
  depends_on   = [google_project_service.required]
}

resource "google_compute_instance" "main_vm" {
  for_each     = local.main_vm
  name         = each.value
  zone         = local.main_vm_zone
  machine_type = var.main_vm_machine_type
  tags         = [local.app_vm_tag]

  boot_disk {
    initialize_params {
      # The family, as for the Temporal server (PR 525 review): it resolves once, when the
      # disk is created, and trusts Google's debian-cloud publisher exactly as the VM
      # already trusts GCE itself; later family updates never replace this disk.
      image = "debian-cloud/debian-12"
      size  = 20
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.main_vm_scratch[each.key].id
    device_name = "ge-data"
  }

  # Egress from the reserved address below; the VPC admits ingress only from IAP (app_iap_ssh).
  network_interface {
    subnetwork = google_compute_subnetwork.app.id
    access_config {
      nat_ip = google_compute_address.main_vm_egress[each.key].address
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

  metadata = merge({
    enable-oslogin          = "TRUE"
    block-project-ssh-keys  = "TRUE"
    enable-guest-attributes = "TRUE"
    ge-registry-host        = local.main_vm_registry
    ge-cloud-sql-instance   = module.ge_database.instance_connection_name
    ge-temporal-endpoint    = "${module.temporal_server.internal_ip}:7233"
    ge-temporal-tls-prefix  = module.temporal_server.tls_secret_prefix
    ge-release-bucket       = google_storage_bucket.main_vm_release[each.key].name
    # The agent looks these up when waiting or publishing. set-release.sh reads the report subscription in Deploy.
    ge-release-changes      = google_pubsub_subscription.release_changes["main"].id
    ge-release-reports      = google_pubsub_subscription.release_reports["main"].id
    ge-release-report-topic = google_pubsub_topic.release_reports["main"].id
    # The worker launches in-app plugins as this account (deploy.env carries it).
    ge-plugin-run-service-account = google_service_account.plugin_run.email
    ge-plugin-run-job             = google_cloud_run_v2_job.plugin_run.name
    ge-plugin-run-region          = google_cloud_run_v2_job.plugin_run.location
    # Each release points the billing job at its control-plane image (deploy.yml).
    ge-billing-job    = google_cloud_run_v2_job.billing[each.key].name
    ge-billing-region = google_cloud_run_v2_job.billing[each.key].location
    # Deploy reads the job location here when it releases the control plane.
    ge-search-v2-build-job    = google_cloud_run_v2_job.search_v2_build[each.key].name
    ge-search-v2-build-region = google_cloud_run_v2_job.search_v2_build[each.key].location
    # Deploy waits on this VM's zero-cache before releasing the web; empty while Zero is off.
    ge-zero-instance = try(google_compute_instance.zero["ge-dev-zero"].name, "")
    ge-zero-zone     = try(google_compute_instance.zero["ge-dev-zero"].zone, "")
    # startup.sh fixes these at boot; releases arrive through the bucket, not metadata.
    ge-compose        = file("${path.module}/../../main-vm/compose.yaml")
    ge-release-script = file("${path.module}/../../main-vm/ge-release.sh")
    startup-script    = file("${path.module}/../../main-vm/startup.sh")
  }, local.sandbox_metadata)

  allow_stopping_for_update = true
  depends_on = [
    google_secret_manager_secret_iam_member.main_vm_reads,
    google_artifact_registry_repository_iam_member.main_vm_pull,
  ]
}

# At 8 GiB (2026-10-24 to 28) hourly peaks reached 84%, leaks and connection bursts held 96 to 98%,
# and Cloud SQL killed Postgres at 98% on 2026-10-27; memory, not a backend count, is what runs out.
resource "google_monitoring_alert_policy" "cloud_sql_memory" {
  for_each              = local.main_vm
  display_name          = "ge-dev-pg memory above 90%"
  combiner              = "OR"
  notification_channels = [for channel in google_monitoring_notification_channel.alerts : channel.id]
  conditions {
    display_name = "memory utilization above 90% for 10 minutes"
    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${module.ge_database.instance_name}\" AND metric.type = \"cloudsql.googleapis.com/database/memory/utilization\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0.9
      duration        = "600s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MEAN"
      }
    }
  }
  documentation {
    content   = "Postgres is near its memory limit, where Cloud SQL kills it and drops every session. Runbook: okf/runbooks/main-vm.md, section Memory."
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# On 2026-11-14 `ge-billing` passes held both cores at 100% for 102 and then 639 minutes, and nothing
# paged; in the 7 days before, the 60 s mean stayed above 90% for 15+ minutes twice (37 and 21 minutes).
resource "google_monitoring_alert_policy" "cloud_sql_cpu" {
  for_each              = local.main_vm
  display_name          = "ge-dev-pg CPU above 90%"
  combiner              = "OR"
  notification_channels = local.alert_channels
  conditions {
    display_name = "CPU utilization above 90% for 15 minutes"
    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${module.ge_database.instance_name}\" AND metric.type = \"cloudsql.googleapis.com/database/cpu/utilization\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0.9
      duration        = "900s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MEAN"
      }
    }
  }
  # Review note: like cloud_sql_memory and cloud_sql_lock_waits, it names its own runbook section
  # (local.runbook names Alerts) and sets no auto_close: a threshold incident closes once the
  # series reads under 90% again, and the series resumes after a restart.
  documentation {
    content   = "Postgres is using nearly all its CPU, so every query on the instance slows down. Runbook: okf/runbooks/main-vm.md, section CPU."
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}

# In the 72 h to 2026-10-28, 10+ lock waiters lasting 10 minutes came three times (88-200
# minutes, peaks 58-126); two were leaked sessions, one ending in an OOM restart.
resource "google_monitoring_alert_policy" "cloud_sql_lock_waits" {
  for_each              = local.main_vm
  display_name          = "ge-dev-pg sessions waiting on locks"
  combiner              = "OR"
  notification_channels = [for channel in google_monitoring_notification_channel.alerts : channel.id]
  conditions {
    display_name = "10+ client sessions waiting on locks for 10 minutes"
    condition_threshold {
      filter          = "resource.type = \"cloudsql_database\" AND resource.labels.database_id = \"${var.project_id}:${module.ge_database.instance_name}\" AND metric.type = \"cloudsql.googleapis.com/database/postgresql/backends_in_wait\" AND metric.label.wait_event_type = \"Lock\" AND metric.label.backend_type = \"client backend\""
      comparison      = "COMPARISON_GT" # Monitoring refuses GE; above 9 sessions is 10 or more.
      threshold_value = 9
      duration        = "600s"
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_MAX"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  documentation {
    content   = "Sessions are queued behind a lock. Runbook: okf/runbooks/main-vm.md, section Lock pile-ups."
    mime_type = "text/markdown"
  }
  depends_on = [google_project_service.required]
}
