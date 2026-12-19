# The platform LiteLLM gateway as a Cloud Run service with a Cloud SQL store.
# One public https origin every lane (laptop Docker, GCP Batch VMs) can dial.

locals {
  name          = "ge-litellm-${var.environment_name}"
  config        = file("${path.module}/../config.yaml")
  header_filter = file("${path.module}/../strip_provider_headers.py")
  secret_ids    = ["master-key", "database-url", "direct-database-url", "openrouter-api-key", "cheaperinference-api-key", "config", "callbacks", "gateway-hook-token"]
}

resource "google_project_service" "apis" {
  for_each = toset([
    "cloudscheduler.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "sqladmin.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])
  service            = each.value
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

# The token LiteLLM's hook sends when it asks the API for a saved key on first use;
# the API's env file holds the same value as GE_METER__GATEWAY_HOOK_TOKEN.
resource "random_password" "gateway_hook_token" {
  length  = 48
  special = false
}

resource "google_secret_manager_secret" "gateway" {
  for_each  = toset(local.secret_ids)
  project   = var.project_id
  secret_id = "${local.name}-${each.value}"
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_version" "master_key" {
  secret      = google_secret_manager_secret.gateway["master-key"].id
  secret_data = "sk-${random_password.master_key.result}"

  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret_version" "database_url" {
  secret = google_secret_manager_secret.gateway["database-url"].id
  # Prisma's Cloud SQL socket form; Cloud Run mounts the instance under /cloudsql.
  secret_data = "postgresql://litellm:${urlencode(random_password.db_password.result)}@localhost/litellm?host=/cloudsql/${google_sql_database_instance.litellm.connection_name}"

  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret_version" "direct_database_url" {
  secret = "projects/${var.project_id}/secrets/${google_secret_manager_secret.gateway["direct-database-url"].secret_id}"
  # LiteLLM's psycopg URL cleanup retains a socket in the authority, unlike ?host=.
  # Review: the pinned 1.109.0 image built both indexes on socket-only Postgres;
  # the principal's test rule excludes automated database-backed smoke tests.
  secret_data = "postgresql://litellm:${urlencode(random_password.db_password.result)}@${urlencode("/cloudsql/${google_sql_database_instance.litellm.connection_name}")}/litellm"

  deletion_policy = "ABANDON"
  enabled         = true
}

resource "google_secret_manager_secret_version" "gateway_hook_token" {
  secret      = google_secret_manager_secret.gateway["gateway-hook-token"].id
  secret_data = random_password.gateway_hook_token.result

  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret_version" "openrouter_api_key" {
  secret      = google_secret_manager_secret.gateway["openrouter-api-key"].id
  secret_data = var.openrouter_api_key

  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret_version" "cheaperinference_api_key" {
  secret      = google_secret_manager_secret.gateway["cheaperinference-api-key"].id
  secret_data = var.cheaperinference_api_key

  deletion_policy = "ABANDON"
}

resource "google_secret_manager_secret_version" "config" {
  secret      = google_secret_manager_secret.gateway["config"].id
  secret_data = local.config

  deletion_policy = "ABANDON"
}

# A separate secret: Cloud Run rejects a mount nested under /config.
resource "google_secret_manager_secret_version" "callbacks" {
  secret      = google_secret_manager_secret.gateway["callbacks"].id
  secret_data = file("${path.module}/../callbacks/ge_callbacks.py")

  deletion_policy = "ABANDON"
}

# Same secret as ge_callbacks.py so both modules mount in /callbacks, as the header filter does in /config.
resource "google_secret_manager_secret_version" "call_records" {
  secret      = google_secret_manager_secret.gateway["callbacks"].id
  secret_data = file("${path.module}/../callbacks/ge_call_records.py")
  depends_on  = [google_secret_manager_secret_version.callbacks]

  deletion_policy = "ABANDON"
}

# The cache rules ge_callbacks.py reads at import, written by scripts/gateway_cache_rules.py.
resource "google_secret_manager_secret_version" "cache_rules" {
  secret      = google_secret_manager_secret.gateway["callbacks"].id
  secret_data = file("${path.module}/../callbacks/ge_cache_rules.json")
  depends_on  = [google_secret_manager_secret_version.call_records]

  deletion_policy = "ABANDON"
}

# Same secret as the yaml so both files mount in /config. A second volume would
# change the order Cloud Run returns, which every plan then shows as a swap.
resource "google_secret_manager_secret_version" "header_filter" {
  secret      = google_secret_manager_secret.gateway["config"].id
  secret_data = local.header_filter
  depends_on  = [google_secret_manager_secret_version.config]

  deletion_policy = "ABANDON"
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
      enabled                        = true
      point_in_time_recovery_enabled = true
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
  secret_id = "projects/${var.project_id}/secrets/${each.value.secret_id}"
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
  project             = var.project_id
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

    # Cloud Run returns these in this order (config, callbacks, cloudsql since 2026-12-01);
    # another order reads as a change on every plan.
    volumes {
      name = "config"
      secret {
        secret = google_secret_manager_secret.gateway["config"].secret_id
        items {
          version = google_secret_manager_secret_version.config.version
          path    = "config.yaml"
        }
        items {
          version = google_secret_manager_secret_version.header_filter.version
          path    = "strip_provider_headers.py"
        }
      }
    }
    volumes {
      name = "callbacks"
      secret {
        secret = google_secret_manager_secret.gateway["callbacks"].secret_id
        items {
          version = google_secret_manager_secret_version.callbacks.version
          path    = "ge_callbacks.py"
        }
        items {
          version = google_secret_manager_secret_version.call_records.version
          path    = "ge_call_records.py"
        }
        items {
          version = google_secret_manager_secret_version.cache_rules.version
          path    = "ge_cache_rules.json"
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
      # LiteLLM's scheduled jobs timed out against Prisma while Cloud Run throttled idle CPU (2026-11-13).
      resources {
        limits            = { cpu = "1", memory = "2Gi" }
        cpu_idle          = false
        startup_cpu_boost = true
      }
      volume_mounts {
        name       = "config"
        mount_path = "/config"
      }
      # In the order Cloud Run returns them, as the volumes above (2026-12-01).
      volume_mounts {
        name       = "callbacks"
        mount_path = "/callbacks"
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
          DIRECT_URL           = "direct-database-url"
          OPENROUTER_API_KEY   = "openrouter-api-key"
          CI_API_KEY           = "cheaperinference-api-key"
          GE_GATEWAY_API_TOKEN = "gateway-hook-token"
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
      # LiteLLM 1.109.0's v2 migration resolver drops `?host=` from the database URL and
      # dials localhost:5432; the v1 resolver's Prisma keeps the socket (2026-11-30).
      # Review finding declined (single-writer migrations): v1 is what 1.100.4 ran by
      # default, v2's lock cannot reach this socket, and two v1 starts queue on Prisma's
      # advisory lock in `migrate deploy`; drop the env once v2 keeps the socket.
      env {
        name  = "USE_V2_MIGRATION_RESOLVER"
        value = "false"
      }
      env {
        name  = "PYTHONPATH"
        value = "/callbacks"
      }
      env {
        name  = "GE_CALL_RECORDS_BUCKET"
        value = google_storage_bucket.call_records.name
      }
      # Where the hook asks for a saved key on its first use; unset, such a call is 503.
      dynamic "env" {
        for_each = var.api_base_url == null ? [] : [var.api_base_url]
        content {
          name  = "GE_GATEWAY_API_URL"
          value = env.value
        }
      }
      startup_probe {
        initial_delay_seconds = 10
        period_seconds        = 10
        # 30 x 10 s = 300 s, under Cloud Run's startup-probe limit on failureThreshold * periodSeconds,
        # "which cannot exceed 600 seconds" (cloud.google.com/run/docs/configuring/healthchecks).
        # Live revision ge-litellm-poc-00018-8dq runs these values (2026-12-17).
        failure_threshold = 30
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
    google_secret_manager_secret_version.direct_database_url,
    google_secret_manager_secret_version.openrouter_api_key,
    google_secret_manager_secret_version.cheaperinference_api_key,
    google_secret_manager_secret_version.config,
    google_secret_manager_secret_version.callbacks,
    google_secret_manager_secret_version.call_records,
    google_secret_manager_secret_version.cache_rules,
    google_storage_bucket_iam_member.gateway_creates_call_records,
    google_secret_manager_secret_version.gateway_hook_token,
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
  ingress              = "INGRESS_TRAFFIC_ALL"
  invoker_iam_disabled = true
  deletion_protection  = false

  template {
    service_account                  = google_service_account.runtime_proxy.email
    timeout                          = "900s"
    max_instance_request_concurrency = 80
    scaling {
      min_instance_count = var.runtime_min_instances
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

resource "google_cloud_run_domain_mapping" "runtime_proxy" {
  count    = var.runtime_public_domain == "" ? 0 : 1
  name     = var.runtime_public_domain
  location = var.region

  metadata {
    namespace = var.project_id
  }

  spec {
    route_name = google_cloud_run_v2_service.runtime_proxy.name
  }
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
      timeout         = "1800s" # A pass reached 300s on 2026-12-14; matches the OpenRouter job.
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

# The pinned image ignores this id, so the job stays manual. 1800s is one
# unmeasured pass, not a second timer.

resource "google_cloud_run_v2_job" "openrouter_catalog_sync" {
  name                = "${local.name}-openrouter-sync"
  location            = var.region
  deletion_protection = false

  template {
    task_count  = 1
    parallelism = 1

    template {
      service_account = google_service_account.catalog_sync.email
      timeout         = "1800s"
      max_retries     = 1

      containers {
        image   = var.catalog_sync_image
        command = ["python", "-m", "ge_core.adapters.provider_sync_cli"]
        resources {
          limits = { cpu = "1", memory = "512Mi" }
        }
        env {
          name  = "GE_PROVIDER_SYNC_ID"
          value = "openrouter"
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
      }
    }
  }

  depends_on = [
    google_cloud_run_v2_service_iam_member.catalog_invokes_gateway,
    google_secret_manager_secret_iam_member.catalog_sync_reads,
    google_secret_manager_secret_version.master_key,
  ]
}


