# The deployer (KTD12) writes the main VM's release to a bucket the VM watches, and waits on
# the VM's report (release_events.tf); only the Deploy workflow on main, in production, may act as it.

resource "google_service_account" "deployer" {
  for_each     = local.main_vm
  account_id   = "ge-dev-deployer"
  display_name = "GE dev main VM deployer"
}

# No setMetadata: that permission covers startup-script, which runs as root at boot.
resource "google_project_iam_custom_role" "deployer" {
  for_each = local.main_vm
  role_id  = "geDevMainVmDeployer"
  title    = "GE dev main VM deployer"
  # get: Deploy reads the plugin-run job's name and region, and where reports arrive, from the VM's metadata.
  permissions = ["compute.instances.get"]
}

resource "google_compute_instance_iam_member" "deployer" {
  for_each      = local.main_vm
  project       = var.project_id
  zone          = local.main_vm_zone
  instance_name = google_compute_instance.main_vm[each.key].name
  role          = google_project_iam_custom_role.deployer[each.key].id
  member        = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# Deploy reads where the Zero VM's reports arrive; a hand release waits on no report (set-zero-release.sh).
resource "google_compute_instance_iam_member" "deployer_reads_zero" {
  for_each      = length(local.main_vm) > 0 ? local.zero_pilot : toset([])
  project       = var.project_id
  zone          = google_compute_instance.zero[each.key].zone
  instance_name = google_compute_instance.zero[each.key].name
  role          = google_project_iam_custom_role.deployer["ge-dev-main"].id
  member        = "serviceAccount:${google_service_account.deployer["ge-dev-main"].email}"
}

# The operator's hand release finds the Zero VM to stop and restart its agent (`gcloud compute ssh`).
resource "google_compute_instance_iam_member" "operator_reads_zero_report" {
  for_each      = length(local.main_vm) > 0 ? local.zero_pilot : toset([])
  project       = var.project_id
  zone          = google_compute_instance.zero[each.key].zone
  instance_name = google_compute_instance.zero[each.key].name
  role          = google_project_iam_custom_role.deployer["ge-dev-main"].id
  member        = var.operator_impersonator_member
}

# release.json: set-release.sh writes it, and its write wakes ge-release.sh. zero.json: Deploy
# writes it, and its write wakes the Zero VM.
locals {
  main_vm_release_bucket = "${var.project_id}-main-vm-release"
}

resource "google_storage_bucket" "main_vm_release" {
  for_each                    = local.main_vm
  name                        = local.main_vm_release_bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
}

resource "google_storage_bucket_iam_member" "deployer_writes_release" {
  for_each = local.main_vm
  bucket   = google_storage_bucket.main_vm_release[each.key].name
  role     = "roles/storage.objectUser"
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# `mise run main-vm:release` runs as the operator, with the deployer's two rights.
resource "google_storage_bucket_iam_member" "operator_writes_release" {
  for_each = local.main_vm
  bucket   = google_storage_bucket.main_vm_release[each.key].name
  role     = "roles/storage.objectUser"
  member   = var.operator_impersonator_member
}

resource "google_compute_instance_iam_member" "operator_reads_release_report" {
  for_each      = local.main_vm
  project       = var.project_id
  zone          = local.main_vm_zone
  instance_name = google_compute_instance.main_vm[each.key].name
  role          = google_project_iam_custom_role.deployer[each.key].id
  member        = var.operator_impersonator_member
}

# Read only: the containers run as this account, so it must not choose its own release.
resource "google_storage_bucket_iam_member" "main_vm_reads_release" {
  for_each = local.main_vm
  bucket   = google_storage_bucket.main_vm_release[each.key].name
  role     = "roles/storage.objectViewer"
  member   = local.runtime_sa_member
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
    # Only deploy.yml on main may act as the deployer; nothing needs a token while
    # main_vm_enabled is off (PR 525 review).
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
