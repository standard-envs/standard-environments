# The credential vault (KTD5): each secret is encrypted by one KMS key and stored
# as one object; only the runtime account can use either.
resource "google_project_service" "vault" {
  project            = var.project_id
  service            = "cloudkms.googleapis.com"
  disable_on_destroy = false
}

resource "google_kms_key_ring" "ge" {
  name       = "ge-dev"
  location   = var.region
  depends_on = [google_project_service.vault]
}

resource "google_kms_crypto_key" "vault" {
  name            = "ge-dev-vault"
  key_ring        = google_kms_key_ring.ge.id
  purpose         = "ENCRYPT_DECRYPT"
  rotation_period = "7776000s"

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_kms_crypto_key_iam_member" "vault_runtime" {
  crypto_key_id = google_kms_crypto_key.vault.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = local.runtime_sa_member
}

resource "google_storage_bucket" "vault" {
  name                        = "${var.project_id}-vault"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  # A revoked secret must be gone: an old generation or a soft-deleted object would
  # stay decryptable by the runtime account (PR 525 review; TM-03).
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

resource "google_storage_bucket_iam_member" "vault_runtime" {
  bucket = google_storage_bucket.vault.name
  role   = "roles/storage.objectAdmin"
  member = local.runtime_sa_member
}

output "vault_kms_key" {
  value = google_kms_crypto_key.vault.id
}

output "vault_bucket" {
  value = google_storage_bucket.vault.name
}
