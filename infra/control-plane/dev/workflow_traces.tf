# The shared Batch runner can list and read every CAS object, including named objects.
resource "google_storage_bucket" "workflow_traces" {
  name                        = "${var.project_id}-workflow-traces"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  depends_on                  = [google_project_service.required["storage.googleapis.com"]]
}

resource "google_project_iam_custom_role" "workflow_traces" {
  project     = var.project_id
  role_id     = "geWorkflowTraces"
  title       = "GE workflow trace objects"
  permissions = ["storage.objects.create", "storage.objects.get", "storage.objects.list", "storage.objects.delete"]
  depends_on  = [google_project_service.required["iam.googleapis.com"]]
}

locals {
  workflow_trace_members = concat(
    var.main_vm_enabled ? [local.runtime_sa_member] : [],
    values(local.developer_members),
  )
}

# Deploy runs as a project owner and needs the bucket's IAM policy on every release.
# Replace the default bindings so project editors and viewers get no bucket grant.
resource "google_storage_bucket_iam_policy" "workflow_traces" {
  bucket = google_storage_bucket.workflow_traces.name
  policy_data = jsonencode({
    bindings = concat(
      [{
        role    = "roles/storage.legacyBucketOwner"
        members = ["projectOwner:${var.project_id}"]
      }],
      length(local.workflow_trace_members) == 0 ? [] : [{
        role    = google_project_iam_custom_role.workflow_traces.id
        members = local.workflow_trace_members
      }],
    )
  })
}
