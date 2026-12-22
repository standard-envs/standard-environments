variable "job_identity_canaries" {
  description = "GE job UUIDs for which to provision a dedicated Batch runner account and managed folder."
  type        = set(string)
  default     = []

  validation {
    condition = alltrue([
      for id in var.job_identity_canaries :
      can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", id))
    ])
    error_message = "Job identity canaries must be canonical lowercase GE job UUIDs."
  }
}

variable "retain_canary_job_objects_role" {
  description = "Keep the shared job-object role after removing the last canary UUID."
  type        = bool
  default     = false
}

locals {
  canary_project_roles = {
    for grant in setproduct(var.job_identity_canaries, local.runner_project_roles) :
    "${grant[0]}/${grant[1]}" => { job_id = grant[0], role = grant[1] }
  }
  canary_image_reads = {
    for grant in setproduct(var.job_identity_canaries, local.trial_image_repositories) :
    "${grant[0]}/${grant[1]}" => { job_id = grant[0], repository = grant[1] }
  }
}

resource "google_service_account" "canary_runner" {
  for_each     = var.job_identity_canaries
  account_id   = "ge-bj-${substr(sha256(each.key), 0, 24)}"
  display_name = "GE Batch job ${each.key}"
  depends_on   = [google_project_service.apis["iam.googleapis.com"]]
}

resource "google_project_iam_member" "canary_runner_roles" {
  for_each = local.canary_project_roles
  project  = var.project_id
  role     = each.value.role
  member   = "serviceAccount:${google_service_account.canary_runner[each.value.job_id].email}"
}

# Review note: this does not narrow a canary yet. Its project-wide reader (canary_runner_roles)
# stays until STA-1424 removes it in a later release, since an IAM change takes minutes to spread.
resource "google_artifact_registry_repository_iam_member" "canary_runner_reads_images" {
  for_each   = local.canary_image_reads
  location   = var.region
  repository = each.value.repository
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.canary_runner[each.value.job_id].email}"
}

resource "google_service_account_iam_member" "worker_uses_canary_runner" {
  for_each           = google_service_account.canary_runner
  service_account_id = each.value.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_storage_managed_folder" "canary_job" {
  for_each = var.job_identity_canaries
  bucket   = google_storage_bucket.batch.name
  name     = "jobs/${each.key}/"
  # The provider removes the managed folder metadata and retains its objects.
  force_destroy = true
}

resource "google_project_iam_custom_role" "canary_job_objects" {
  count       = var.retain_canary_job_objects_role || length(var.job_identity_canaries) > 0 ? 1 : 0
  project     = var.project_id
  role_id     = "geBatchJobObjects"
  title       = "GE Batch job objects"
  permissions = ["storage.objects.create", "storage.objects.delete", "storage.objects.get", "storage.objects.list"]
  # GCS requires create and delete to replace the job's phase markers and relay
  # pointers. The bucket keeps deleted and replaced generations restorable for
  # 90 days under its soft-delete policy.

  depends_on = [google_project_service.apis["iam.googleapis.com"]]
}

resource "google_storage_managed_folder_iam_member" "canary_job_objects" {
  for_each       = google_storage_managed_folder.canary_job
  bucket         = each.value.bucket
  managed_folder = each.value.name
  role           = google_project_iam_custom_role.canary_job_objects[0].id
  member         = "serviceAccount:${google_service_account.canary_runner[each.key].email}"
}

resource "google_storage_bucket_iam_member" "canary_cas_read" {
  for_each = google_service_account.canary_runner
  bucket   = data.google_storage_bucket.cas.name
  role     = "roles/storage.objectViewer"
  member   = "serviceAccount:${each.value.email}"
}

resource "google_storage_bucket_iam_member" "canary_cas_trees" {
  for_each = google_service_account.canary_runner
  bucket   = data.google_storage_bucket.cas.name
  role     = "roles/storage.objectCreator"
  member   = "serviceAccount:${each.value.email}"

  condition {
    title      = "runner-cas-trees"
    expression = local.cas_trees
  }
}

output "canary_runner_service_accounts" {
  description = "Job UUID to VM account for GE_GCPBATCH__CANARY_RUNNER_SERVICE_ACCOUNTS."
  value       = { for id, runner in google_service_account.canary_runner : id => runner.email }
}
