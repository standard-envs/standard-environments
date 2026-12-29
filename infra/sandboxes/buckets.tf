# What a sandbox saved. A VM gets signed URLs into it, never a role on it.

resource "google_storage_bucket" "outputs" {
  project                     = var.project_id
  name                        = "${var.project_id}-sandbox-outputs"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  depends_on                  = [google_project_service.apis]

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_storage_bucket_iam_member" "launcher_outputs" {
  bucket = google_storage_bucket.outputs.name
  role   = "roles/storage.objectAdmin"
  member = local.launcher_member
}

resource "google_project_iam_custom_role" "bake_recipes" {
  project     = var.project_id
  role_id     = "seSandboxHostBakeRecipes"
  title       = "Sandbox host bake: manage recipe objects"
  permissions = ["storage.objects.create", "storage.objects.get", "storage.objects.delete"]
  depends_on  = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "deployer_bake_recipes" {
  bucket = google_storage_bucket.outputs.name
  role   = google_project_iam_custom_role.bake_recipes.id
  member = local.deployer_member
  condition {
    title      = "sandbox-host-bake-recipes-only"
    expression = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.outputs.name}/objects/bake/\")"
  }
}

resource "google_storage_bucket_iam_member" "baker_recipes" {
  bucket = google_storage_bucket.outputs.name
  role   = google_project_iam_custom_role.bake_recipes.id
  member = local.baker_member
  condition {
    title      = "sandbox-host-bake-recipes-only"
    expression = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.outputs.name}/objects/bake/\")"
  }
}

# App keys a sandbox may use, apart from the vault the worker cleanup sweeps.
# A revoked or replaced secret must leave no old generation or soft-deleted copy.

resource "google_storage_bucket" "sandbox_secrets" {
  project                     = var.project_id
  name                        = "${var.project_id}-sandbox-secrets"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  depends_on                  = [google_project_service.apis]

  versioning {
    enabled = false
  }
  soft_delete_policy {
    retention_duration_seconds = 0
  }

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_storage_bucket_iam_member" "api_sandbox_secrets" {
  bucket = google_storage_bucket.sandbox_secrets.name
  role   = "roles/storage.objectAdmin"
  member = local.api_member
}
