# The private refinement service (ADR-0086): its accounts, service, files and images.
# Its code and its releases live in another repository; deployer.tf is that repository's way in.

data "google_project" "this" {}

locals {
  name               = "ge-refinement"
  pack_upload_prefix = "state-pack-uploads/"
  accounts = {
    service  = { id = local.name, title = "GE refinement service" }
    job      = { id = "${local.name}-job", title = "GE refinement job VM" }
    deployer = { id = "${local.name}-deployer", title = "GE refinement deployer" }
    push     = { id = "${local.name}-push", title = "GE refinement job event push" }
    signer   = { id = "${local.name}-pack-signer", title = "GE State Pack upload signer" }
  }
  members = { for key, account in google_service_account.this : key => "serviceAccount:${account.email}" }

  # The app's own accounts, made by infra/control-plane/dev and infra/gcpbatch.
  api_member    = "serviceAccount:ge-dev-runtime@${var.project_id}.iam.gserviceaccount.com"
  worker_member = "serviceAccount:ge-batch-worker@${var.project_id}.iam.gserviceaccount.com"

  # A project role reaches all of its kind, so no files, images or secrets here; batch.jobsEditor has no
  # narrower form (ADR-0086).
  project_roles = {
    service = ["roles/batch.jobsEditor", "roles/cloudsql.client", "roles/cloudsql.instanceUser"]
    job     = ["roles/batch.agentReporter", "roles/logging.logWriter"]
  }
}

resource "google_service_account" "this" {
  for_each     = local.accounts
  account_id   = each.value.id
  display_name = each.value.title
}

resource "google_project_iam_member" "roles" {
  for_each = merge([for key, roles in local.project_roles : { for role in roles : "${key} ${role}" => { key = key, role = role } }]...)
  project  = var.project_id
  role     = each.value.role
  member   = local.members[each.value.key]
}

# The proxy on a job's VM needs this to reach the database server, where the account has no user. The project has
# other servers, and a job works on files an agent wrote, so it reaches this one only.
resource "google_project_iam_member" "job_reaches_the_database_server" {
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = local.members["job"]
  condition {
    title      = "${var.cloud_sql_instance} only"
    expression = "resource.name == \"projects/${var.project_id}/instances/${var.cloud_sql_instance}\" && resource.service == \"sqladmin.googleapis.com\""
  }
}

resource "google_service_account_iam_member" "service_starts_jobs_as" {
  service_account_id = google_service_account.this["job"].name
  role               = "roles/iam.serviceAccountUser"
  member             = local.members["service"]
}

resource "google_project_iam_custom_role" "sign_pack_uploads" {
  role_id     = "geRefinementSignPackUploads"
  title       = "Sign State Pack uploads"
  permissions = ["iam.serviceAccounts.signBlob"]
}

resource "google_service_account_iam_binding" "sign_pack_uploads" {
  service_account_id = google_service_account.this["signer"].name
  role               = google_project_iam_custom_role.sign_pack_uploads.id
  members            = [local.members["service"]]
}

# The private repository deploys the image, settings, traffic and scaling; this only makes the service exist.
resource "google_cloud_run_v2_service" "refinement" {
  name                = local.name
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_ALL"
  deletion_protection = true

  template {
    service_account = google_service_account.this["service"].email
    containers {
      image = "us-docker.pkg.dev/cloudrun/container/hello@sha256:45f624e3d74a837045cf4494e261de2ba0e0f82049144a77852eaaeda9fce323"
    }
  }

  lifecycle {
    ignore_changes = [template, traffic, scaling, client, client_version, launch_stage]
  }
}

# Each release updates the database's tables with this job before it moves traffic. It runs as the
# service, the one account with a login there. The release sets its image and command.
resource "google_cloud_run_v2_job" "updates" {
  name                = "${local.name}-updates"
  location            = var.region
  deletion_protection = true

  template {
    template {
      service_account = google_service_account.this["service"].email
      containers {
        image = "us-docker.pkg.dev/cloudrun/container/job@sha256:294def81003bcc370b203d203d9d436210b9618c974b87a54003b9b3c61c41e0"
      }
    }
  }

  lifecycle {
    ignore_changes = [template, client, client_version, launch_stage]
  }
}

# The full list for this role: one added by hand is removed on the next release. A job asks for its own run's
# access. The deployer can call the service too, since run.developer includes run.routes.invoke.
resource "google_cloud_run_v2_service_iam_binding" "callers" {
  name     = google_cloud_run_v2_service.refinement.name
  location = var.region
  role     = "roles/run.invoker"
  members  = [local.api_member, local.worker_member, local.members["push"], local.members["job"]]
}

resource "google_storage_bucket" "files" {
  name                        = "${var.project_id}-refinement"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  cors {
    origin          = var.hub_origins
    method          = ["PUT"]
    response_header = ["Content-Type", "x-goog-content-length-range", "x-goog-if-generation-match"]
    max_age_seconds = 3600
  }

  lifecycle_rule {
    action {
      type = "Delete"
    }
    condition {
      age            = 1
      matches_prefix = [local.pack_upload_prefix]
    }
  }

  # A deleted workflow's or person's files must be gone. Google keeps them for 7 days by default.
  soft_delete_policy {
    retention_duration_seconds = 0
  }
}

resource "google_project_iam_custom_role" "objects" {
  role_id     = "geRefinementObjects"
  title       = "GE refinement files"
  permissions = ["storage.objects.create", "storage.objects.get", "storage.objects.list", "storage.objects.delete"]
}

resource "google_project_iam_custom_role" "stage_pack_uploads" {
  role_id     = "geRefinementStagePackUploads"
  title       = "Stage State Pack uploads"
  permissions = ["storage.objects.create"]
}

# The bucket's whole policy, so project editors and viewers get no grant on it (as workflow_traces.tf).
resource "google_storage_bucket_iam_policy" "files" {
  bucket = google_storage_bucket.files.name
  policy_data = jsonencode({
    # The Google provider sends version 3 on writes and omits it from policy_data on read.
    bindings = [
      {
        role    = "roles/storage.legacyBucketOwner"
        members = ["projectOwner:${var.project_id}"]
      },
      {
        role    = google_project_iam_custom_role.objects.id
        members = [local.members["service"]]
      },
      {
        role    = google_project_iam_custom_role.stage_pack_uploads.id
        members = [local.members["signer"]]
        condition = {
          title      = "State Pack staging only"
          expression = "resource.name.startsWith('projects/_/buckets/${google_storage_bucket.files.name}/objects/${local.pack_upload_prefix}')"
        }
      },
    ]
  })
}

# Every job's key for the app and password for the database are worked out from this and the job's id.
# Terraform makes the secret; a person adds its versions (README.md), so no value enters state.
resource "google_secret_manager_secret" "job_keys" {
  secret_id = "${local.name}-job-keys"
  replication {
    auto {}
  }
}

# The full list for this role: with the secret, a job could work out every other job's password.
resource "google_secret_manager_secret_iam_binding" "job_keys" {
  secret_id = google_secret_manager_secret.job_keys.secret_id
  role      = "roles/secretmanager.secretAccessor"
  members   = [local.members["service"]]
}

resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = local.name
  format        = "DOCKER"
}

# The service's account is no reader: Cloud Run's own agent pulls its image, and starting a job only names one.
# The app's project-wide reader roles reach this repository too.
resource "google_artifact_registry_repository_iam_binding" "images" {
  for_each = {
    "roles/artifactregistry.reader" = local.members["job"]
    "roles/artifactregistry.writer" = local.members["deployer"]
  }
  location   = var.region
  repository = google_artifact_registry_repository.images.repository_id
  role       = each.key
  members    = [each.value]
}
