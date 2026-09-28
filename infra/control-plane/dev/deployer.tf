# The deployer (KTD12) sets and reads the main VM's metadata; only the Deploy workflow on
# main, in production, may act as it. A release trusts only `ge-release` (ge-release.sh).

resource "google_service_account" "deployer" {
  for_each     = local.main_vm
  account_id   = "ge-dev-deployer"
  display_name = "GE dev main VM deployer"
}

resource "google_project_iam_custom_role" "deployer" {
  for_each    = local.main_vm
  role_id     = "geDevMainVmDeployer"
  title       = "GE dev main VM deployer"
  permissions = ["compute.instances.get", "compute.instances.getGuestAttributes", "compute.instances.setMetadata"]
}

# Bound on the one instance, never the project. setMetadata covers every key, so a
# rewritten startup-script would run at the next boot; the deployer cannot reboot.
resource "google_compute_instance_iam_member" "deployer" {
  for_each      = local.main_vm
  project       = var.project_id
  zone          = local.main_vm_zone
  instance_name = google_compute_instance.main_vm[each.key].name
  role          = google_project_iam_custom_role.deployer[each.key].id
  member        = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# gcloud waits on the setMetadata operation; a zone operation cannot be granted on
# an instance, so this one read is project-level, as for geBatchReserver.
resource "google_project_iam_custom_role" "deployer_operations" {
  for_each    = local.main_vm
  role_id     = "geDevMainVmDeployerOperations"
  title       = "GE dev main VM deployer operation reads"
  permissions = ["compute.zoneOperations.get"]
}

resource "google_project_iam_member" "deployer_operations" {
  for_each = local.main_vm
  project  = var.project_id
  role     = google_project_iam_custom_role.deployer_operations[each.key].id
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# Setting metadata on an instance that runs as the runtime account requires this.
resource "google_service_account_iam_member" "deployer_acts_as_runtime" {
  for_each           = local.main_vm
  service_account_id = "projects/${var.project_id}/serviceAccounts/${module.ge_database.runtime_service_account}"
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# Its own pool: a binding matches every provider in a pool, so sharing the
# migrations pool would let a deploy token act as the migrator, and the reverse.
resource "google_iam_workload_identity_pool" "github_deploy" {
  for_each                  = local.main_vm
  project                   = var.project_id
  workload_identity_pool_id = "ge-dev-github-deploy"
  display_name              = "GE dev GitHub deploy"
  description               = "Keyless identity for the Deploy workflow's main VM release."
}

resource "google_iam_workload_identity_pool_provider" "github_deploy" {
  for_each                           = local.main_vm
  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github_deploy[each.key].workload_identity_pool_id
  workload_identity_pool_provider_id = "main-vm-deploy"
  display_name                       = "Main VM deploy"

  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.workflow_ref"  = "assertion.workflow_ref"
  }
  attribute_condition = join(" && ", [
    "assertion.repository == '${var.github_repository}'",
    "assertion.repository_id == '${var.github_repository_id}'",
    "assertion.repository_owner_id == '${var.github_repository_owner_id}'",
    "assertion.ref == 'refs/heads/main'",
    "assertion.sub == '${var.github_oidc_subject_prefix}:environment:${var.github_deploy_environment}'",
    "assertion.workflow_ref == '${var.github_repository}/.github/workflows/deploy.yml@refs/heads/main'",
  ])

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account_iam_member" "github_deployer" {
  for_each           = local.main_vm
  service_account_id = google_service_account.deployer[each.key].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github_deploy[each.key].name}/attribute.repository_id/${var.github_repository_id}"
}
