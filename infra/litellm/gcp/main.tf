# The platform LiteLLM gateway as a Cloud Run service with a Cloud SQL store.
# One public https origin every lane (laptop Docker, GCP Batch VMs) can dial.

locals {
  name                 = "ge-litellm-${var.environment_name}"
  config               = file("${path.module}/../config.yaml")
  secret_ids           = ["master-key", "database-url", "openrouter-api-key", "cheaperinference-api-key", "config"]
  runtime_edge_enabled = var.runtime_edge_domain != null
}

resource "google_project_service" "apis" {
  for_each = toset([
    "cloudscheduler.googleapis.com",
    "run.googleapis.com",
    "sqladmin.googleapis.com",
    "secretmanager.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

resource "google_project_service" "compute" {
  count              = local.runtime_edge_enabled ? 1 : 0
  service            = "compute.googleapis.com"
  disable_on_destroy = false
}

# -- secrets ------------------------------------------------------------------

resource "random_password" "master_key" {
  length  = 40
  special = false
}

resource "random_password" "db_password" {
  length  = 32
  special = false
}

resource "google_secret_manager_secret" "gateway" {
  for_each  = toset(local.secret_ids)
  secret_id = "${local.name}-${each.value}"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "master_key" {
  secret      = google_secret_manager_secret.gateway["master-key"].id
  secret_data = "sk-${random_password.master_key.result}"
}

resource "google_secret_manager_secret_version" "database_url" {
  secret = google_secret_manager_secret.gateway["database-url"].id
  # Prisma's Cloud SQL socket form; Cloud Run mounts the instance under /cloudsql.
  secret_data = "postgresql://litellm:${urlencode(random_password.db_password.result)}@localhost/litellm?host=/cloudsql/${google_sql_database_instance.litellm.connection_name}"
}

resource "google_secret_manager_secret_version" "openrouter_api_key" {
  secret      = google_secret_manager_secret.gateway["openrouter-api-key"].id
  secret_data = var.openrouter_api_key
}

resource "google_secret_manager_secret_version" "cheaperinference_api_key" {
  secret      = google_secret_manager_secret.gateway["cheaperinference-api-key"].id
  secret_data = var.cheaperinference_api_key
}

resource "google_secret_manager_secret_version" "config" {
  secret      = google_secret_manager_secret.gateway["config"].id
  secret_data = local.config
}

# -- database -----------------------------------------------------------------

resource "google_sql_database_instance" "litellm" {
  name                = "${local.name}-pg"
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = true
  settings {
    # Shared-core tiers exist only on the Enterprise edition; the API defaults to Enterprise Plus.
    edition                     = "ENTERPRISE"
    tier                        = var.sql_tier
    availability_type           = "ZONAL"
    disk_size                   = 10
    disk_type                   = "PD_HDD"
    deletion_protection_enabled = true
    connector_enforcement       = "REQUIRED"
    ip_configuration {
      # Reached only through the Cloud SQL connector; no authorized networks.
      ipv4_enabled = true
      ssl_mode     = "ENCRYPTED_ONLY"
    }
    backup_configuration {
      enabled = false
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_sql_database" "litellm" {
  name     = "litellm"
  instance = google_sql_database_instance.litellm.name
}

resource "google_sql_user" "litellm" {
  name     = "litellm"
  instance = google_sql_database_instance.litellm.name
  password = random_password.db_password.result
}

# -- identity -----------------------------------------------------------------

resource "google_service_account" "gateway" {
  account_id   = local.name
  display_name = "GE LiteLLM gateway (Cloud Run)"
}

resource "google_service_account" "runtime_proxy" {
  account_id   = "${local.name}-runtime"
  display_name = "GE LiteLLM inference-only runtime facade"
}

resource "google_service_account" "control_plane" {
  account_id   = "${local.name}-control"
  display_name = "GE LiteLLM management client"
}

resource "google_service_account" "catalog_sync" {
  account_id   = "${local.name}-catalog-sync"
  display_name = "GE CheaperInference catalog sync"
}

resource "google_service_account" "catalog_scheduler" {
  account_id   = "${local.name}-ci-schedule"
  display_name = "GE CheaperInference catalog scheduler"
}

resource "google_project_iam_member" "gateway_sql_client" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.gateway.email}"
}

resource "google_secret_manager_secret_iam_member" "gateway_reads" {
  for_each  = google_secret_manager_secret.gateway
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.gateway.email}"
}

resource "google_secret_manager_secret_iam_member" "catalog_sync_reads" {
  for_each = toset([
    "master-key",
    "cheaperinference-api-key",
  ])
  secret_id = google_secret_manager_secret.gateway[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.catalog_sync.email}"
}

resource "google_service_account_iam_member" "control_plane_impersonator" {
  for_each           = var.control_plane_impersonator_members
  service_account_id = google_service_account.control_plane.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

# -- service ------------------------------------------------------------------

resource "google_cloud_run_v2_service" "gateway" {
  name                = local.name
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = false

  template {
    service_account                  = google_service_account.gateway.email
    timeout                          = "900s"
    max_instance_request_concurrency = 80
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    volumes {
      name = "config"
      secret {
        secret = google_secret_manager_secret.gateway["config"].secret_id
        items {
          version = "latest"
          path    = "config.yaml"
        }
      }
    }
    volumes {
      name = "cloudsql"
      cloud_sql_instance {
        instances = [google_sql_database_instance.litellm.connection_name]
      }
    }

    containers {
      image = var.litellm_image
      args  = ["--config", "/config/config.yaml", "--port", "4000"]
      ports {
        container_port = 4000
      }
      resources {
        limits            = { cpu = "1", memory = "2Gi" }
        cpu_idle          = true
        startup_cpu_boost = true
      }
      volume_mounts {
        name       = "config"
        mount_path = "/config"
      }
      volume_mounts {
        name       = "cloudsql"
        mount_path = "/cloudsql"
      }
      dynamic "env" {
        for_each = {
          LITELLM_MASTER_KEY   = "master-key"
          LITELLM_DATABASE_URL = "database-url"
          DATABASE_URL         = "database-url"
          OPENROUTER_API_KEY   = "openrouter-api-key"
          CI_API_KEY           = "cheaperinference-api-key"
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gateway[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
      env {
        name  = "LITELLM_LOG"
        value = "INFO"
      }
      startup_probe {
        initial_delay_seconds = 10
        period_seconds        = 10
        failure_threshold     = 30
        http_get {
          path = "/health/liveliness"
          port = 4000
        }
      }
    }
  }

  depends_on = [
    google_secret_manager_secret_version.master_key,
    google_secret_manager_secret_version.database_url,
    google_secret_manager_secret_version.openrouter_api_key,
    google_secret_manager_secret_version.cheaperinference_api_key,
    google_secret_manager_secret_version.config,
    google_secret_manager_secret_iam_member.gateway_reads,
    google_project_iam_member.gateway_sql_client,
    google_sql_user.litellm,
  ]
}

moved {
  from = google_cloud_run_v2_service_iam_member.public
  to   = google_cloud_run_v2_service_iam_member.public[0]
}

resource "google_cloud_run_v2_service_iam_member" "public" {
  count    = var.legacy_public_management_enabled ? 1 : 0
  name     = google_cloud_run_v2_service.gateway.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# Only the facade, catalog sync, and named GE control-plane principals can
# invoke the management origin. LiteLLM keys remain a second auth layer.
resource "google_cloud_run_v2_service_iam_member" "runtime_invokes_gateway" {
  name     = google_cloud_run_v2_service.gateway.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.runtime_proxy.email}"
}

resource "google_cloud_run_v2_service_iam_member" "catalog_invokes_gateway" {
  name     = google_cloud_run_v2_service.gateway.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.catalog_sync.email}"
}

resource "google_cloud_run_v2_service_iam_member" "control_plane_invokes_gateway" {
  name     = google_cloud_run_v2_service.gateway.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.control_plane.email}"
}

resource "google_cloud_run_v2_service_iam_member" "management_invoker" {
  for_each = var.management_invoker_members
  name     = google_cloud_run_v2_service.gateway.name
  location = var.region
  role     = "roles/run.invoker"
  member   = each.value
}

resource "google_cloud_run_v2_service" "runtime_proxy" {
  name                 = "${local.name}-runtime"
  location             = var.region
  ingress              = var.runtime_edge_ingress_restricted ? "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" : "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  template {
    service_account                  = google_service_account.runtime_proxy.email
    timeout                          = "900s"
    max_instance_request_concurrency = 80
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }

    containers {
      image = var.runtime_proxy_image
      ports {
        container_port = 8080
      }
      resources {
        limits            = { cpu = "1", memory = "512Mi" }
        cpu_idle          = true
        startup_cpu_boost = true
      }
      env {
        name  = "GE_GATEWAY_UPSTREAM_URL"
        value = google_cloud_run_v2_service.gateway.uri
      }
      env {
        name  = "GE_GATEWAY_UPSTREAM_AUDIENCE"
        value = google_cloud_run_v2_service.gateway.uri
      }
      startup_probe {
        initial_delay_seconds = 1
        period_seconds        = 5
        failure_threshold     = 12
        http_get {
          path = "/healthz"
          port = 8080
        }
      }
    }
  }

  depends_on = [google_cloud_run_v2_service_iam_member.runtime_invokes_gateway]
}

resource "google_cloud_run_v2_service_iam_member" "runtime_public" {
  name     = google_cloud_run_v2_service.runtime_proxy.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# -- public runtime edge ------------------------------------------------------

resource "google_compute_global_address" "runtime_edge" {
  count        = local.runtime_edge_enabled ? 1 : 0
  name         = "${local.name}-runtime"
  address_type = "EXTERNAL"
  ip_version   = "IPV4"
  depends_on   = [google_project_service.compute]
}

resource "google_compute_region_network_endpoint_group" "runtime_edge" {
  count                 = local.runtime_edge_enabled ? 1 : 0
  name                  = "${local.name}-runtime"
  region                = var.region
  network_endpoint_type = "SERVERLESS"
  cloud_run {
    service = google_cloud_run_v2_service.runtime_proxy.name
  }
  depends_on = [google_project_service.compute]
}

resource "google_compute_security_policy" "runtime_edge" {
  count       = local.runtime_edge_enabled ? 1 : 0
  name        = "${local.name}-runtime"
  description = "Rate-limit the public inference facade before requests reach Cloud Run."

  rule {
    action      = "rate_based_ban"
    priority    = 1000
    description = "Bound request floods while preserving the shared Cloud NAT fleet."
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action   = "allow"
      exceed_action    = "deny(429)"
      enforce_on_key   = "IP"
      ban_duration_sec = 300
      rate_limit_threshold {
        count        = var.runtime_edge_rate_limit_requests_per_minute
        interval_sec = 60
      }
      ban_threshold {
        count        = var.runtime_edge_ban_requests_per_minute
        interval_sec = 60
      }
    }
  }

  rule {
    action   = "allow"
    priority = 2147483647
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
  }
  depends_on = [google_project_service.compute]
}

resource "google_compute_backend_service" "runtime_edge" {
  count                 = local.runtime_edge_enabled ? 1 : 0
  name                  = "${local.name}-runtime"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTP"
  security_policy       = google_compute_security_policy.runtime_edge[0].id
  backend {
    group = google_compute_region_network_endpoint_group.runtime_edge[0].id
  }
  log_config {
    enable      = true
    sample_rate = var.runtime_edge_log_sample_rate
  }
}

resource "google_compute_url_map" "runtime_edge" {
  count           = local.runtime_edge_enabled ? 1 : 0
  name            = "${local.name}-runtime"
  default_service = google_compute_backend_service.runtime_edge[0].id
}

resource "google_compute_managed_ssl_certificate" "runtime_edge" {
  count = local.runtime_edge_enabled ? 1 : 0
  name  = "${substr(local.name, 0, 46)}-rt-${substr(sha256(coalesce(var.runtime_edge_domain, "edge-disabled")), 0, 12)}"
  managed {
    domains = [var.runtime_edge_domain]
  }
  lifecycle {
    create_before_destroy = true
  }
  depends_on = [google_project_service.compute]
}

resource "google_compute_ssl_policy" "runtime_edge" {
  count           = local.runtime_edge_enabled ? 1 : 0
  name            = "${local.name}-runtime"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
  depends_on      = [google_project_service.compute]
}

resource "google_compute_target_https_proxy" "runtime_edge" {
  count            = local.runtime_edge_enabled ? 1 : 0
  name             = "${local.name}-runtime"
  url_map          = google_compute_url_map.runtime_edge[0].id
  ssl_certificates = [google_compute_managed_ssl_certificate.runtime_edge[0].id]
  ssl_policy       = google_compute_ssl_policy.runtime_edge[0].id
}

resource "google_compute_global_forwarding_rule" "runtime_edge" {
  count                 = local.runtime_edge_enabled ? 1 : 0
  name                  = "${local.name}-runtime"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.runtime_edge[0].address
  port_range            = "443"
  target                = google_compute_target_https_proxy.runtime_edge[0].id
}

# -- CheaperInference catalog refresh ----------------------------------------

resource "google_cloud_run_v2_job" "catalog_sync" {
  name                = "${local.name}-catalog-sync"
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.catalog_sync.email
      timeout         = "300s"
      max_retries     = 1

      containers {
        image = var.catalog_sync_image
        resources {
          limits = { cpu = "1", memory = "512Mi" }
        }
        env {
          name  = "GE_METER__LITELLM_BASE_URL"
          value = google_cloud_run_v2_service.gateway.uri
        }
        env {
          name  = "GE_METER__LITELLM_IDENTITY_TOKEN_AUDIENCE"
          value = google_cloud_run_v2_service.gateway.uri
        }
        env {
          name = "GE_METER__LITELLM_MASTER_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gateway["master-key"].secret_id
              version = "latest"
            }
          }
        }
        env {
          name = "CI_API_KEY"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.gateway["cheaperinference-api-key"].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.catalog_invokes_gateway,
    google_secret_manager_secret_iam_member.catalog_sync_reads,
    google_secret_manager_secret_version.master_key,
    google_secret_manager_secret_version.cheaperinference_api_key,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "scheduler_runs_catalog_sync" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_job.catalog_sync.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.catalog_scheduler.email}"
}

resource "google_cloud_scheduler_job" "catalog_sync" {
  name        = "${local.name}-catalog-sync"
  description = "Refresh CheaperInference model registrations before the 24-hour freshness cutoff."
  region      = var.region
  schedule    = "17 */6 * * *"
  time_zone   = "Etc/UTC"

  retry_config {
    retry_count          = 3
    min_backoff_duration = "30s"
    max_backoff_duration = "300s"
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.catalog_sync.name}:run"
    body        = base64encode("{}")
    headers     = { "Content-Type" = "application/json" }
    oauth_token {
      service_account_email = google_service_account.catalog_scheduler.email
    }
  }

  depends_on = [
    google_project_service.apis["cloudscheduler.googleapis.com"],
    google_cloud_run_v2_job_iam_member.scheduler_runs_catalog_sync,
  ]
}
