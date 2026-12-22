mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values          = { name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github" }
}

override_resource {
  target          = module.ge_database.google_service_account.runtime
  override_during = plan
  values = {
    email = "runtime@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/runtime@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.developer
  override_during = plan
  values = {
    email = "developer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/developer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_project_iam_custom_role.workflow_traces
  override_during = plan
  values          = { id = "projects/test/roles/geWorkflowTraces" }
}

run "live_batches_have_a_private_bucket" {
  command = plan

  variables {
    main_vm_enabled = true
    developers      = { ada = "user:ada@example.com" }
  }

  assert {
    condition = (
      google_storage_bucket.workflow_traces.name == "${var.project_id}-workflow-traces"
      && google_storage_bucket.workflow_traces.location == var.region
      && google_storage_bucket.workflow_traces.uniform_bucket_level_access
      && google_storage_bucket.workflow_traces.public_access_prevention == "enforced"
      && !google_storage_bucket.workflow_traces.force_destroy
      && length(google_storage_bucket.workflow_traces.lifecycle_rule) == 0
    )
    error_message = "Live workflow traces need their own private regional bucket without automatic expiry."
  }

  assert {
    condition = google_project_iam_custom_role.workflow_traces.permissions == toset([
      "storage.objects.create", "storage.objects.get", "storage.objects.list", "storage.objects.delete",
    ])
    error_message = "The API can create, read, list and delete objects without managing the bucket."
  }

  assert {
    condition = (
      google_storage_bucket_iam_policy.workflow_traces.bucket == "${var.project_id}-workflow-traces"
      && jsondecode(google_storage_bucket_iam_policy.workflow_traces.policy_data).bindings == [
        {
          role    = "roles/storage.legacyBucketOwner"
          members = ["projectOwner:${var.project_id}"]
        },
        {
          role    = "projects/test/roles/geWorkflowTraces"
          members = ["serviceAccount:runtime@test.iam.gserviceaccount.com", "serviceAccount:developer@test.iam.gserviceaccount.com"]
        },
      ]
    )
    error_message = "Keep Deploy's owner access, exclude project editors and viewers, and grant object access to runtime and developers alone."
  }
}

run "without_runtime_or_developers_deploy_keeps_the_bucket" {
  command = plan

  variables {
    main_vm_enabled = false
    zero_enabled    = false
    developers      = {}
  }

  assert {
    condition = jsondecode(google_storage_bucket_iam_policy.workflow_traces.policy_data).bindings == [
      {
        role    = "roles/storage.legacyBucketOwner"
        members = ["projectOwner:${var.project_id}"]
      },
    ]
    error_message = "An empty roster and disabled VM leave just the project owner binding."
  }
}

run "developers_can_serve_the_api_without_the_vm" {
  command = plan

  variables {
    main_vm_enabled = false
    zero_enabled    = false
    developers      = { ada = "user:ada@example.com" }
  }

  assert {
    condition = jsondecode(google_storage_bucket_iam_policy.workflow_traces.policy_data).bindings[1].members == [
      "serviceAccount:developer@test.iam.gserviceaccount.com",
    ]
    error_message = "Disabling the VM removes its binding and keeps developer access."
  }
}
