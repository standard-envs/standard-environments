# Signs the short certificates that open SSH to a sandbox. A VM holds only the public half.

resource "google_kms_key_ring" "sandboxes" {
  project    = var.project_id
  name       = "se-sandboxes"
  location   = var.region
  depends_on = [google_project_service.apis]
}

resource "google_kms_crypto_key" "ssh_ca" {
  name     = "ssh-ca"
  key_ring = google_kms_key_ring.sandboxes.id
  purpose  = "ASYMMETRIC_SIGN"

  version_template {
    # Google's algorithm page marks P-256 and Ed25519 as not recommended (2026-12-22).
    algorithm = "EC_SIGN_P384_SHA384"
  }

  # Every host image trusts this key, so a new one would lock every sandbox.
  lifecycle {
    prevent_destroy = true
  }
}

# Signs and reads the public key, on this key only.
resource "google_kms_crypto_key_iam_member" "api_signs" {
  crypto_key_id = google_kms_crypto_key.ssh_ca.id
  role          = "roles/cloudkms.signerVerifier"
  member        = local.api_member
}

resource "google_kms_crypto_key_iam_member" "deployer_reads_ssh_ca" {
  crypto_key_id = google_kms_crypto_key.ssh_ca.id
  role          = "roles/cloudkms.publicKeyViewer"
  member        = local.deployer_member
}

resource "google_kms_crypto_key_iam_member" "baker_reads_ssh_ca" {
  crypto_key_id = google_kms_crypto_key.ssh_ca.id
  role          = "roles/cloudkms.publicKeyViewer"
  member        = local.baker_member
}
