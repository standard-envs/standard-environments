# The private refinement service (ADR-0086): its accounts, service, files and images.
# Its code and its releases live in another repository; deployer.tf is that repository's way in.

data "google_project" "this" {}

locals {
  name = "ge-refinement"
  accounts = {
    service  = { id = local.name, title = "GE refinement service" }
    job      = { id = "${local.name}-job", title = "GE refinement job VM" }
    deployer = { id = "${local.name}-deployer", title = "GE refinement deployer" }
    push     = { id = "${local.name}-push", title = "GE refinement job event push" }
  }
  members = { for key, account in google_service_account.this : key => "serviceAccount:${account.email}" }

  # The app's own accounts, made by infra/control-plane/dev and infra/gcpbatch.
  api_member    = "serviceAccount:ge-dev-runtime@${var.project_id}.iam.gserviceaccount.com"
  worker_member = "serviceAccount:ge-batch-worker@${var.project_id}.iam.gserviceaccount.com"

  # A project role reaches every resource of its kind, so files, images and secrets are never here.
  # batch.jobsEditor has no narrower form: the service could cancel the app's own jobs (ADR-0086).
  # All jobs run as one account, so it reaches no file or database: any job could then read them all.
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

resource "google_service_account_iam_member" "service_starts_jobs_as" {
  service_account_id = google_service_account.this["job"].name
  role               = "roles/iam.serviceAccountUser"
  member             = local.members["service"]
}

# The private repository deploys the image, settings and traffic; this only makes the service exist.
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
    ignore_changes = [template, traffic, client, client_version, launch_stage]
  }
}

# The full list for this role: one added by hand is removed on the next release. The deployer can
# call the service too, since run.developer includes run.routes.invoke.
resource "google_cloud_run_v2_service_iam_binding" "callers" {
  name     = google_cloud_run_v2_service.refinement.name
  location = var.region
  role     = "roles/run.invoker"
  members  = [local.api_member, local.worker_member, local.members["push"]]
}

resource "google_storage_bucket" "files" {
  name                        = "${var.project_id}-refinement"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
}

resource "google_project_iam_custom_role" "objects" {
  role_id     = "geRefinementObjects"
  title       = "GE refinement files"
  permissions = ["storage.objects.create", "storage.objects.get", "storage.objects.list", "storage.objects.delete"]
}

# The bucket's whole policy, so project editors and viewers get no grant on it (as workflow_traces.tf).
resource "google_storage_bucket_iam_policy" "files" {
  bucket = google_storage_bucket.files.name
  policy_data = jsonencode({
    bindings = [
      {
        role    = "roles/storage.legacyBucketOwner"
        members = ["projectOwner:${var.project_id}"]
      },
      {
        role    = google_project_iam_custom_role.objects.id
        members = [local.members["service"]]
      },
    ]
  })
}

resource "google_artifact_registry_repository" "images" {
  location      = var.region
  repository_id = local.name
  format        = "DOCKER"
}

# The service's account is no reader: Cloud Run's own agent pulls its image, and starting a job only names one.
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
