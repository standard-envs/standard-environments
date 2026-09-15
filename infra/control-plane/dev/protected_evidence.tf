# Stop managing the superseded protected-evidence resources without deleting
# any bucket, evidence objects, or IAM policy applied by another operator.
removed {
  from = google_storage_bucket.protected_cli_evidence

  lifecycle {
    destroy = false
  }
}

removed {
  from = google_storage_bucket_iam_policy.protected_cli_evidence

  lifecycle {
    destroy = false
  }
}
