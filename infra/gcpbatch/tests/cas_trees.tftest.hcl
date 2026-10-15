mock_provider "google" {}

# U9 (2026-10-02): phase trees and runner wheels go to the shared CAS bucket. The VM and
# the worker may create objects under `sha256/` there but never overwrite or delete one.
run "trees_land_in_the_cas_create_only" {
  command = plan

  assert {
    condition = alltrue([
      for member in [google_storage_bucket_iam_member.runner_cas_trees, google_storage_bucket_iam_member.worker_cas_trees] :
      member.role == "roles/storage.objectCreator"
      && member.condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/sha256/\")"
    ])
    error_message = "The runner and the worker create under the CAS's sha256/ only; objectCreator cannot overwrite or delete."
  }

  assert {
    condition     = google_storage_bucket_iam_member.worker_cas_read.role == "roles/storage.objectViewer"
    error_message = "The worker reads phase trees back from the CAS to ingest them."
  }
}

run "worker_deletes_only_named_plugin_run_files" {
  command = plan

  override_resource {
    target = google_project_iam_custom_role.plugin_run_cleanup
    override_during = plan
    values = { id = "projects/ge-test/roles/gePluginRunCleanup" }
  }
  override_resource {
    target = google_service_account.worker
    override_during = plan
    values = {
      email = "ge-batch-worker@ge-test.iam.gserviceaccount.com"
      name = "projects/ge-test/serviceAccounts/ge-batch-worker@ge-test.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      google_project_iam_custom_role.plugin_run_cleanup.permissions == toset(["storage.objects.delete"])
      && google_storage_bucket_iam_member.worker_plugin_run_cleanup.role == google_project_iam_custom_role.plugin_run_cleanup.id
      && google_storage_bucket_iam_member.worker_plugin_run_cleanup.member == "serviceAccount:${google_service_account.worker.email}"
      && google_storage_bucket_iam_member.worker_plugin_run_cleanup.condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-cas/objects/plugin-runs/\")"
    )
    error_message = "Only the worker may delete named plugin run files; sha256/ objects stay create-only."
  }
}
