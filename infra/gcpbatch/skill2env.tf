# Disabled by default; creator and validator identities cannot forge each other's receipts.
variable "skill2env_enabled" {
  type    = bool
  default = false
}

locals {
  skill2env_phases = var.skill2env_enabled ? toset(["generation", "validation"]) : toset([])
}

resource "google_service_account" "skill2env" {
  for_each     = local.skill2env_phases
  account_id   = "ge-skill2env-${each.key}"
  display_name = "GE Skill2Env ${each.key} VM"
}

resource "google_service_account_iam_member" "worker_uses_skill2env" {
  for_each           = local.skill2env_phases
  service_account_id = google_service_account.skill2env[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_project_iam_member" "skill2env_roles" {
  for_each = var.skill2env_enabled ? {
    for entry in setproduct(["generation", "validation"], ["roles/batch.agentReporter", "roles/logging.logWriter", "roles/artifactregistry.reader"]) :
    "${entry[0]}-${entry[1]}" => { phase = entry[0], role = entry[1] }
  } : {}
  project = var.project_id
  role    = each.value.role
  member  = "serviceAccount:${google_service_account.skill2env[each.value.phase].email}"
}

resource "google_storage_bucket_iam_member" "skill2env_read" {
  for_each = local.skill2env_phases
  bucket   = google_storage_bucket.batch.name
  role     = "roles/storage.objectViewer"
  member   = "serviceAccount:${google_service_account.skill2env[each.key].email}"
  condition {
    title      = "skill2env_inputs_${each.key}"
    expression = "resource.name.startsWith('projects/_/buckets/${google_storage_bucket.batch.name}/objects/sha256/') || resource.name.startsWith('projects/_/buckets/${google_storage_bucket.batch.name}/objects/skill2env/control/') || resource.name.startsWith('projects/_/buckets/${google_storage_bucket.batch.name}/objects/skill2env/generation/')"
  }
}

resource "google_storage_bucket_iam_member" "skill2env_write" {
  for_each = local.skill2env_phases
  bucket   = google_storage_bucket.batch.name
  role     = "roles/storage.objectCreator"
  member   = "serviceAccount:${google_service_account.skill2env[each.key].email}"
  condition {
    title      = "skill2env_outputs_${each.key}"
    expression = "resource.name.startsWith('projects/_/buckets/${google_storage_bucket.batch.name}/objects/skill2env/${each.key}/')"
  }
}

resource "google_storage_bucket_iam_member" "skill2env_cas_read" {
  for_each = local.skill2env_phases
  bucket   = data.google_storage_bucket.cas.name
  role     = "roles/storage.objectViewer"
  member   = "serviceAccount:${google_service_account.skill2env[each.key].email}"
}

resource "google_storage_bucket_iam_member" "skill2env_cas_write" {
  count  = var.skill2env_enabled ? 1 : 0
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.skill2env["validation"].email}"
}

output "skill2env_service_accounts" {
  value = { for phase, account in google_service_account.skill2env : phase => account.email }
}

resource "google_project_iam_member" "worker_skill2env_secrets" {
  count   = var.skill2env_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "ge-skill2env-secrets-only"
    expression = "resource.name.startsWith('projects/${data.google_project.this.number}/secrets/ge-skill2env-')"
  }
}

# Native Codex token rotation can add a sealed version only in conversion secrets.
resource "google_project_iam_member" "skill2env_rotation" {
  count   = var.skill2env_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/secretmanager.secretVersionAdder"
  member  = "serviceAccount:${google_service_account.skill2env["generation"].email}"
  condition {
    title      = "ge-skill2env-native-rotation"
    expression = "resource.name.startsWith('projects/${data.google_project.this.number}/secrets/ge-skill2env-')"
  }
}
