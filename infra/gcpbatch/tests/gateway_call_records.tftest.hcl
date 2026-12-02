mock_provider "google" {}

# STA-98: the worker lists and deletes gateway call records. The grant lives in this root,
# which Deploy applies whole; Deploy's gateway job applies only the gateway's Cloud Run services.
run "worker_lists_and_deletes_call_records_only" {
  command = plan

  override_resource {
    target          = google_project_iam_custom_role.call_record_deletion
    override_during = plan
    values          = { id = "projects/ge-test/roles/geGatewayCallRecordDeletion" }
  }
  override_resource {
    target          = google_service_account.worker
    override_during = plan
    values = {
      email = "ge-batch-worker@ge-test.iam.gserviceaccount.com"
      name  = "projects/ge-test/serviceAccounts/ge-batch-worker@ge-test.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      google_project_iam_custom_role.call_record_deletion.permissions == toset(["storage.objects.list", "storage.objects.delete"])
      && google_storage_bucket_iam_member.worker_deletes_call_records.bucket == "${var.project_id}-gateway-calls"
      && google_storage_bucket_iam_member.worker_deletes_call_records.role == google_project_iam_custom_role.call_record_deletion.id
      && google_storage_bucket_iam_member.worker_deletes_call_records.member == "serviceAccount:${google_service_account.worker.email}"
    )
    error_message = "Only the worker may list and delete call-record objects, with the grant on the call-records bucket."
  }
}
