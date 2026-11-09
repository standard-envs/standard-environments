# Each row in var.developers is a trusted contributor's own identity for a local backend on
# shared data (CONTRIBUTING.md section 3); its vault grants reach every user's stored credentials.

locals {
  developer_members = {
    for name, account in google_service_account.developer : name => "serviceAccount:${account.email}"
  }
  developer_project_grants = {
    for pair in setproduct(keys(var.developers), [
      "roles/cloudsql.client",
      "roles/cloudsql.instanceUser",
      "roles/serviceusage.serviceUsageConsumer",
    ]) : "${pair[0]}/${pair[1]}" => { developer = pair[0], role = pair[1] }
  }
}

resource "google_service_account" "developer" {
  for_each     = var.developers
  account_id   = "ge-dev-${each.key}"
  display_name = "GE developer ${each.key}"
}

# The contributor's own login acts as this account and no other.
resource "google_service_account_iam_member" "developer_login" {
  for_each           = var.developers
  service_account_id = google_service_account.developer[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

# signBlob on itself, so a laptop signs download URLs without a hosted account.
resource "google_service_account_iam_member" "developer_signs_urls" {
  for_each           = var.developers
  service_account_id = google_service_account.developer[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.developer_members[each.key]
}

resource "google_project_iam_member" "developer" {
  for_each = local.developer_project_grants
  project  = var.project_id
  role     = each.value.role
  member   = local.developer_members[each.value.developer]
}

resource "google_storage_bucket_iam_member" "developer_cas" {
  for_each = var.developers
  bucket   = "${var.project_id}-cas"
  role     = "projects/${var.project_id}/roles/gePocCasRuntime"
  member   = local.developer_members[each.key]
}

resource "google_storage_bucket_iam_member" "developer_vault" {
  for_each = var.developers
  bucket   = google_storage_bucket.vault.name
  role     = "roles/storage.objectAdmin"
  member   = local.developer_members[each.key]
}

resource "google_kms_crypto_key_iam_member" "developer_vault" {
  for_each      = var.developers
  crypto_key_id = google_kms_crypto_key.vault.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = local.developer_members[each.key]
}

# Application DML comes from grant_developer.sql, run as the migrator with this user as developer_user,
# which also covers tables later migrations add. Merge migrations take no fence; a snapshot restore's
# fence does not revoke this login and it drops these grants, so the restore runbooks stop these
# backends first and re-run this grant afterwards.
resource "google_sql_user" "developer" {
  for_each        = var.developers
  project         = var.project_id
  name            = trimsuffix(google_service_account.developer[each.key].email, ".gserviceaccount.com")
  instance        = module.ge_database.instance_name
  type            = "CLOUD_IAM_SERVICE_ACCOUNT"
  deletion_policy = "ABANDON"
}

output "developer_service_accounts" {
  value = { for name, account in google_service_account.developer : name => account.email }
}
