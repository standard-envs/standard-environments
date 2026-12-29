# The Cloud Run job that bakes the shared sandbox host image under its own service account.
# alerting.tf emails failed or timed-out executions and failed updates (`sandbox_bake_*`).

locals {
  sandbox_baker = var.main_vm_enabled && var.sandbox_settings_enabled ? local.main_vm : toset([])
  sandbox_bake_outputs = {
    sandbox_project_id               = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_project_id, "")
    vms_subnetwork                   = try(data.terraform_remote_state.sandboxes[0].outputs.vms_subnetwork, "")
    outputs_bucket                   = try(data.terraform_remote_state.sandboxes[0].outputs.outputs_bucket, "")
    ssh_ca_key_version               = try(data.terraform_remote_state.sandboxes[0].outputs.ssh_ca_key_version, "")
    environment_name                 = try(data.terraform_remote_state.sandboxes[0].outputs.environment_name, "")
    sandbox_bake_events_subscription = try(data.terraform_remote_state.sandboxes[0].outputs.sandbox_bake_events_subscription, "")
  }
  sandbox_bake_ready = (
    length(local.sandbox_baker) > 0
    && alltrue([for value in values(local.sandbox_bake_outputs) : value != null && value != ""])
  )
  sandbox_bake_job = local.sandbox_bake_ready ? local.main_vm : toset([])
}

resource "google_service_account" "sandbox_baker" {
  for_each     = local.sandbox_baker
  account_id   = "ge-dev-sandbox-baker"
  display_name = "GE dev sandbox host image baker"
  depends_on   = [google_project_service.required]
}

resource "google_cloud_run_v2_job" "sandbox_bake" {
  for_each            = local.sandbox_bake_job
  name                = "ge-sandbox-base-bake"
  location            = var.region
  deletion_protection = false

  # Review finding invalid (PR 5128, Code rule 12): task_count/parallelism/max_retries express
  # single-controller serialization, 7200s raises Cloud Run's 600s default above the 3600s guest
  # build, and cpu/memory are required Cloud Run machine sizing approved in STA-1845 (2026-12-29).
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account       = google_service_account.sandbox_baker[each.key].email
      execution_environment = "EXECUTION_ENVIRONMENT_GEN2"
      max_retries           = 0
      # Guest bake waits up to 3600 s plus provisioning, promotion and cleanup margin.
      timeout = "7200s"
      containers {
        # Terraform sets the job template; each Deploy dispatch sets image and dispatch ID args.
        image   = "us-docker.pkg.dev/cloudrun/container/job@sha256:294def81003bcc370b203d203d9d436210b9618c974b87a54003b9b3c61c41e0"
        command = ["python", "/app/scripts/sandbox_bake_job.py"]
        resources {
          limits = {
            cpu    = "1"
            memory = "1Gi"
          }
        }
        env {
          name  = "GE_RELEASE_BUCKET"
          value = google_storage_bucket.main_vm_release[each.key].name
        }
        env {
          name  = "GE_SANDBOX_PROJECT"
          value = local.sandbox_bake_outputs.sandbox_project_id
        }
        env {
          name  = "GE_SANDBOX_SUBNETWORK"
          value = local.sandbox_bake_outputs.vms_subnetwork
        }
        env {
          name  = "GE_SANDBOX_OUTPUTS_BUCKET"
          value = local.sandbox_bake_outputs.outputs_bucket
        }
        env {
          name  = "GE_SANDBOX_SSH_CA_KEY"
          value = local.sandbox_bake_outputs.ssh_ca_key_version
        }
        env {
          name  = "GE_SANDBOX_ENVIRONMENT"
          value = local.sandbox_bake_outputs.environment_name
        }
        env {
          name  = "GE_SANDBOX_BAKE_EVENTS_SUBSCRIPTION"
          value = local.sandbox_bake_outputs.sandbox_bake_events_subscription
        }
        env {
          name  = "GE_SANDBOX_BAKER_ACCOUNT"
          value = google_service_account.sandbox_baker[each.key].email
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      template[0].template[0].containers[0].args,
      client,
      client_version,
      launch_stage,
    ]
  }

  depends_on = [google_project_service.required]
}

# Exact-object grants keep the baker away from release.json, zero.json and bucket listing.
resource "google_project_iam_custom_role" "sandbox_bake_input_read" {
  for_each    = local.sandbox_baker
  project     = var.project_id
  role_id     = "geSandboxBakeInputRead"
  title       = "GE sandbox base bake: read staged input"
  permissions = ["storage.objects.get"]
  depends_on  = [google_project_service.required]
}

resource "google_storage_bucket_iam_member" "sandbox_baker_reads_input" {
  for_each = local.sandbox_baker
  bucket   = google_storage_bucket.main_vm_release[each.key].name
  role     = google_project_iam_custom_role.sandbox_bake_input_read[each.key].id
  member   = "serviceAccount:${google_service_account.sandbox_baker[each.key].email}"
  condition {
    title      = "sandbox-base-input-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.main_vm_release[each.key].name}/objects/sandbox-base/input\""
  }
}

resource "google_project_iam_custom_role" "sandbox_bake_state" {
  for_each    = local.sandbox_baker
  project     = var.project_id
  role_id     = "geSandboxBakeState"
  title       = "GE sandbox base bake: manage state object"
  permissions = ["storage.objects.create", "storage.objects.delete", "storage.objects.get"]
  depends_on  = [google_project_service.required]
}

resource "google_storage_bucket_iam_member" "sandbox_baker_manages_state" {
  for_each = local.sandbox_baker
  bucket   = google_storage_bucket.main_vm_release[each.key].name
  role     = google_project_iam_custom_role.sandbox_bake_state[each.key].id
  member   = "serviceAccount:${google_service_account.sandbox_baker[each.key].email}"
  condition {
    title      = "sandbox-base-state-only"
    expression = "resource.name == \"projects/_/buckets/${google_storage_bucket.main_vm_release[each.key].name}/objects/sandbox-base/state.json\""
  }
}

resource "google_service_account_iam_member" "deployer_acts_as_sandbox_baker" {
  for_each           = local.sandbox_baker
  service_account_id = google_service_account.sandbox_baker[each.key].name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[each.key].email}"
}

# Job-scoped only; run.operations.get is project-only in GCP IAM and delete stays omitted.
resource "google_project_iam_custom_role" "sandbox_bake_deployer" {
  for_each = local.sandbox_bake_job
  project  = var.project_id
  role_id  = "geDevSandboxBakeDeployer"
  title    = "GE dev sandbox base bake job deployer"
  permissions = [
    "run.executions.get",
    "run.jobs.get",
    "run.jobs.run",
    "run.jobs.update",
  ]
  depends_on = [google_project_service.required]
}

resource "google_cloud_run_v2_job_iam_member" "deployer_runs_sandbox_bake_job" {
  for_each = local.sandbox_bake_job
  name     = google_cloud_run_v2_job.sandbox_bake[each.key].name
  location = google_cloud_run_v2_job.sandbox_bake[each.key].location
  role     = google_project_iam_custom_role.sandbox_bake_deployer[each.key].id
  member   = "serviceAccount:${google_service_account.deployer[each.key].email}"
}
