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

variable "retain_team_private_asset_reader_role" {
  description = "Keep the shared private team asset reader role after removing the last private asset grant."
  type        = bool
  default     = false
}

variable "team_private_asset_buckets" {
  description = "Restricted private GCS buckets in this project allowed for team_private_asset_grants; empty by default."
  type        = set(string)
  default     = []

  validation {
    condition = alltrue([
      for bucket in var.team_private_asset_buckets :
      can(regex("^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", bucket)) &&
      !strcontains(bucket, "..") &&
      !startswith(bucket, "goog") &&
      !can(regex("^[0-9]{1,3}(\\.[0-9]{1,3}){3}$", bucket))
    ])
    error_message = "Each team private asset bucket must be a valid lowercase GCS bucket name (no consecutive dots, IP address form or goog prefix)."
  }
}

variable "team_private_asset_grants" {
  description = "Opt-in per-job private team asset reads keyed by asset id; buckets must be listed in team_private_asset_buckets. Exact-object entries require generation and checksum metadata; trailing-slash entries are prefixes. See ADR-0036 for the contract and unverified metadata caveat."
  type = map(object({
    job_id        = string
    bucket        = string
    object_prefix = string
    generation    = optional(string)
    checksum      = optional(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for asset in values(var.team_private_asset_grants) :
      contains(var.job_identity_canaries, asset.job_id)
    ])
    error_message = "Each private asset grant must name a GE job UUID listed in job_identity_canaries."
  }
  # GCP IAM condition titles allow 100 characters; "team-private-asset-" is 19.
  validation {
    condition = alltrue([
      for key in keys(var.team_private_asset_grants) :
      can(regex("^[a-z0-9][a-z0-9-]{0,80}$", key))
    ])
    error_message = "Each private asset id must be lowercase letters, digits or hyphens, at most 81 characters (GCP IAM condition titles allow 100, including the 19-character prefix)."
  }
  validation {
    condition = alltrue([
      for asset in values(var.team_private_asset_grants) :
      contains(var.team_private_asset_buckets, asset.bucket)
    ])
    error_message = "Each private asset grant must name a bucket listed in team_private_asset_buckets."
  }
  validation {
    condition = alltrue([
      for asset in values(var.team_private_asset_grants) :
      can(regex("^[A-Za-z0-9._/-]+$", asset.object_prefix)) &&
      !startswith(asset.object_prefix, "/") &&
      !strcontains(asset.object_prefix, "..") &&
      alltrue([
        for segment in split("/", trimsuffix(asset.object_prefix, "/")) :
        segment != "" && segment != "."
      ])
    ])
    error_message = "Each private asset object_prefix must be a safe relative object path without empty or dot segments, wildcards or CEL characters."
  }
  # GCS generations are signed int64 values. On 2026-12-22 the digit check accepted 9223372036854775808.
  validation {
    condition = alltrue([
      for asset in values(var.team_private_asset_grants) :
      asset.generation == null
      ? endswith(asset.object_prefix, "/")
      : try(tonumber(regex("^[1-9][0-9]{0,18}$", asset.generation)) <= 9223372036854775807, false)
    ])
    error_message = "Use a decimal GCS generation from 1 through 9223372036854775807 without leading zeros. Only a trailing-slash prefix may omit the generation."
  }
  # SHA-256 is 32 bytes, so its lowercase hex digest is 64 characters.
  validation {
    condition = alltrue([
      for asset in values(var.team_private_asset_grants) :
      endswith(asset.object_prefix, "/")
      ? (asset.checksum == null || can(regex("^sha256:[0-9a-f]{64}$", asset.checksum)))
      : (asset.checksum != null && can(regex("^sha256:[0-9a-f]{64}$", asset.checksum)))
    ])
    error_message = "Each exact-object private asset grant (object_prefix with no trailing /) needs a sha256:<64 lowercase hex> checksum; add a trailing / for a prefix grant that may omit it."
  }
}

resource "google_project_iam_custom_role" "team_private_asset_reader" {
  count       = var.retain_team_private_asset_reader_role || length(var.team_private_asset_grants) > 0 ? 1 : 0
  project     = var.project_id
  role_id     = "geTeamPrivateAssetReader"
  title       = "GE team private asset reader"
  permissions = ["storage.objects.get"]

  depends_on = [google_project_service.apis["iam.googleapis.com"]]
}

data "google_storage_bucket" "team_private_asset" {
  for_each = var.team_private_asset_buckets
  name     = each.value
}

locals {
  # Known project buckets to refuse; Batch and CAS come from this root's data,
  # and the rest from sibling roots (the Cloud SQL export bucket has no fixed name).
  team_private_asset_reserved_buckets = toset([
    google_storage_bucket.batch.name,
    data.google_storage_bucket.cas.name,
    "${var.project_id}-gateway-calls",
    "${var.project_id}-tfstate",
    "${var.project_id}-vault",
    "${var.project_id}-workflow-traces",
    "${var.project_id}-main-vm-release",
  ])
}

resource "google_storage_bucket_iam_member" "team_private_asset_read" {
  for_each = var.team_private_asset_grants
  bucket   = each.value.bucket
  role     = google_project_iam_custom_role.team_private_asset_reader[0].id
  member   = "serviceAccount:${google_service_account.canary_runner[each.value.job_id].email}"

  lifecycle {
    precondition {
      condition = (
        !contains(local.team_private_asset_reserved_buckets, each.value.bucket) &&
        tostring(data.google_storage_bucket.team_private_asset[each.value.bucket].project_number) == data.google_project.this.number &&
        data.google_storage_bucket.team_private_asset[each.value.bucket].uniform_bucket_level_access
      )
      error_message = "Private team asset grants need an allowlisted bucket in this project with uniform bucket-level access, and cannot target a known project bucket (Batch, CAS, gateway-calls, tfstate, vault, workflow-traces or main-vm-release)."
    }
  }

  condition {
    title       = "team-private-asset-${each.key}"
    description = "job ${each.value.job_id} ${endswith(each.value.object_prefix, "/") ? "prefix" : "exact object"}"
    expression  = endswith(each.value.object_prefix, "/") ? "resource.name.startsWith(\"projects/_/buckets/${each.value.bucket}/objects/${each.value.object_prefix}\")" : "resource.name == \"projects/_/buckets/${each.value.bucket}/objects/${each.value.object_prefix}\""
  }
}
