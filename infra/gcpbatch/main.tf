# GCP Batch execution lane for ticket 121. Declares everything the runtime
# consumes by name: network, service accounts, registry, staging bucket, and
# the instance template Batch jobs are created from. Ingress is denied to every
# VM; egress leaves through Cloud NAT, or through the VM's own temporary public
# address when the runtime sets GE_GCPBATCH__EXTERNAL_IP (NAT bills per GiB).

locals {
  name   = "ge-batch"
  labels = { ge-managed = "true", ge-env = var.environment_name }
  apis = [
    "batch.googleapis.com",
    "compute.googleapis.com",
    "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com",
    "storage.googleapis.com",
    "logging.googleapis.com",
    "iam.googleapis.com",
    # The worker is impersonated (OQ4), and minting its token calls this API.
    "iamcredentials.googleapis.com",
    # Batch job notifications and the control plane's consumers (batch_events.tf).
    "pubsub.googleapis.com",
  ]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}

# Enabled until 2026-10-05 by the retired EC2 lane's registry-puller file.
moved {
  from = google_project_service.registry_identity["iamcredentials.googleapis.com"]
  to   = google_project_service.apis["iamcredentials.googleapis.com"]
}

# ---------------------------------------------------------------- network --

resource "google_compute_network" "vpc" {
  name                    = "${local.name}-vpc"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

# One private subnet, router, and NAT per candidate region (R26, KTD9).
# us-east1 predates the map and keeps its unsuffixed names via the moved blocks.
locals {
  region_suffix = { for r in keys(var.regions) : r => r == "us-east1" ? "" : "-${r}" }
}

resource "google_compute_subnetwork" "subnet" {
  for_each                 = var.regions
  name                     = "${local.name}-subnet${local.region_suffix[each.key]}"
  region                   = each.key
  network                  = google_compute_network.vpc.id
  ip_cidr_range            = each.value.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_router" "router" {
  for_each = var.regions
  name     = "${local.name}-router${local.region_suffix[each.key]}"
  region   = each.key
  network  = google_compute_network.vpc.id
}

resource "google_compute_router_nat" "nat" {
  for_each                           = var.regions
  name                               = "${local.name}-nat${local.region_suffix[each.key]}"
  router                             = google_compute_router.router[each.key].name
  region                             = each.key
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
  # AUTO_ONLY: these addresses were never fixed, so nothing outside allowlists them and a
  # VM leaving by its own address (GE_GCPBATCH__EXTERNAL_IP) breaks no allowlist (review).
  # Static 64 ports dropped agents' parallel api.anthropic.com connections, and doubling
  # from 64 lagged npm's burst (78,710 drops on five VMs at 384-2,043 ports, 2026-10-30).
  # Dynamic allocation needs endpoint-independent mapping off.
  enable_dynamic_port_allocation      = true
  enable_endpoint_independent_mapping = false
  min_ports_per_vm                    = 4096
  max_ports_per_vm                    = 65536
  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

moved {
  from = google_compute_subnetwork.subnet
  to   = google_compute_subnetwork.subnet["us-east1"]
}

moved {
  from = google_compute_router.router
  to   = google_compute_router.router["us-east1"]
}

moved {
  from = google_compute_router_nat.nat
  to   = google_compute_router_nat.nat["us-east1"]
}

resource "google_compute_firewall" "deny_ingress" {
  name      = "${local.name}-deny-ingress"
  network   = google_compute_network.vpc.name
  direction = "INGRESS"
  priority  = 1000
  deny { protocol = "all" }
  source_ranges = ["0.0.0.0/0"]
}

resource "google_compute_firewall" "allow_egress" {
  name      = "${local.name}-allow-egress"
  network   = google_compute_network.vpc.name
  direction = "EGRESS"
  priority  = 1000
  allow { protocol = "all" }
  destination_ranges = ["0.0.0.0/0"]
}

# ------------------------------------------------------- service accounts --

# Identity of the Batch VM. Reads images, reads/writes the staging bucket,
# reads only the secrets the worker binds to it per job (bound at runtime).
resource "google_service_account" "runner" {
  account_id   = "${local.name}-runner"
  display_name = "GE Batch runner VM"
}

locals {
  runner_project_roles = toset([
    "roles/batch.agentReporter",
    "roles/logging.logWriter",
    "roles/artifactregistry.reader",
    # The storage client bills API calls to the project as quota project.
    "roles/serviceusage.serviceUsageConsumer",
  ])
}

resource "google_project_iam_member" "runner_roles" {
  for_each = local.runner_project_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.runner.email}"
}

# Identity of the worker that submits jobs. This is the platform compute
# credential (121: platform-credentialed, never BYOK).
resource "google_service_account" "worker" {
  account_id   = "${local.name}-worker"
  display_name = "GE Batch worker (job submitter)"
}

resource "google_project_iam_member" "worker_roles" {
  for_each = toset([
    "roles/batch.jobsEditor",
    # Metadata/list only; payload access is never granted to the worker.
    "roles/secretmanager.viewer",
    "roles/logging.viewer",
    "roles/serviceusage.serviceUsageConsumer",
    # Resolves the runner image tag to its digest at launch (166).
    "roles/artifactregistry.reader",
  ])
  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.worker.email}"
}

# A grant on a repository that does not exist fails the apply, so a project names its own.
variable "runner_image_repositories" {
  description = "Repositories a runner builder publishes the runner image to (infra/runner-builder), beyond the one here."
  type        = set(string)
  default     = []
}

# This project's repositories that hold a trial's images.
locals {
  trial_image_repositories = setunion(var.runner_image_repositories, [
    google_artifact_registry_repository.ge.repository_id,
    google_artifact_registry_repository.source_mirror.repository_id,
  ])
}

# Review note: this does not narrow the runner yet. Its project-wide reader (runner_project_roles)
# stays until STA-1424 removes it in a later release, since an IAM change takes minutes to spread.
resource "google_artifact_registry_repository_iam_member" "runner_reads_images" {
  for_each   = local.trial_image_repositories
  location   = var.region
  repository = each.value
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.runner.email}"
}

# The worker resolves the runner image and sizes each image a job stages. A size it
# cannot read refuses a hosted team; any other job only warns and may get too small a disk.
# Review note: this does not narrow the worker yet. Its project-wide reader (worker_roles) stays
# until STA-1424 removes it in a later release, since an IAM change takes minutes to spread.
resource "google_artifact_registry_repository_iam_member" "worker_reads_images" {
  for_each   = local.trial_image_repositories
  location   = var.region
  repository = each.value
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.worker.email}"
}

data "google_project" "this" {
  project_id = var.project_id
}

# Create/delete/bind only the per-job secrets the lane mints (`ge-job-<uuid>`).
resource "google_project_iam_member" "worker_job_secrets" {
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "ge-job-secrets-only"
    expression = "resource.name.startsWith(\"projects/${data.google_project.this.number}/secrets/ge-job-\")"
  }
}

# Plugin runs and Task QA generations each carry an isolated credential secret.
resource "google_project_iam_member" "worker_plugin_secrets" {
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "ge-plugin-secrets-only"
    expression = "resource.name.startsWith(\"projects/${data.google_project.this.number}/secrets/ge-plugin-\") || resource.name.startsWith(\"projects/${data.google_project.this.number}/secrets/ge-task-qa-\")"
  }
}

# Batch needs the submitter to act as the VM's service account.
resource "google_service_account_iam_member" "worker_uses_runner" {
  service_account_id = google_service_account.runner.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.worker.email}"
}

# OQ4 (2026-10-02): no key. The main VM's runtime account impersonates this worker
# (infra/control-plane/dev); these principals may too, for a laptop worker.
variable "batch_worker_token_creators" {
  description = "Principals besides the main VM that may act as the Batch worker."
  type        = set(string)
}

resource "google_service_account_iam_member" "worker_impersonators" {
  for_each           = var.batch_worker_token_creators
  service_account_id = google_service_account.worker.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

# ------------------------------------------------------------- registry --

locals {
  # Builds cleaned by age; never a package Terraform pins by digest (catalog-sync is, in
  # infra/litellm/gcp). The publisher refuses task images under these (registry_cleanup).
  registry_cleanup = jsondecode(file("${path.module}/../../packages/ge-core/src/ge_core/registry_cleanup.json"))
  runner_packages  = local.registry_cleanup.runner_packages
}

resource "google_artifact_registry_repository" "ge" {
  location      = var.region
  repository_id = local.registry_cleanup.repository
  format        = "DOCKER"
  labels        = local.labels
  # Tags move: the worker resolves `:main` to a digest at every launch, so a
  # rebuild republishes the tag instead of pinning a digest (principal, 2026-09-03).
  docker_config { immutable_tags = false }
  # U10 (2026-10-02): superseded batch-runner builds stop billing. Each phase resolves
  # its configured tag at launch, so only untagged builds go; any tag named stays.
  cleanup_policy_dry_run = false
  cleanup_policies {
    id     = "delete-old-runner-builds"
    action = "DELETE"
    condition {
      # A superseded runner digest pin is the one config this can remove; every launch
      # HEADs a pinned digest and refuses it by name once the registry answers 404.
      tag_state = "UNTAGGED"
      # Prefix match is all Artifact Registry offers; `batch-runner` is the only live
      # package with it (2,467 audited 2026-10-02), and `record_image`, the one writer
      # of task images, refuses any new `ge/batch-runner*` path (`ImagePathReserved`).
      package_name_prefixes = local.runner_packages
      older_than            = "2592000s"
    }
  }
  # Codex PR 616: a queued job's digest was :main at launch, so deleting it needs ten
  # newer builds within its placement budget (hours); runner images rebuild only when
  # the toolchain contract moves, never ten times in hours, so the KEEP rule covers it.
  cleanup_policies {
    id     = "keep-recent-runner-builds"
    action = "KEEP"
    most_recent_versions {
      package_name_prefixes = local.runner_packages
      keep_count            = 10
    }
  }
  depends_on = [google_project_service.apis]
}

# -------------------------------------------------------------- storage --

resource "google_storage_bucket" "batch" {
  name                        = "${var.project_id}-batch"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  labels                      = local.labels
  # 453: the record of every finished run; nothing here is deleted by age.
  # 454: whatever deletes or overwrites an object, it stays restorable for 90 days.
  soft_delete_policy {
    retention_duration_seconds = 7776000
  }
}

# A Batch VM cannot overwrite stored trees; only run and conversion outputs are writable.
# Reading is unconditional because GCS evaluates `objects.list` on the bucket, not a prefix.
resource "google_storage_bucket_iam_member" "runner_batch_read" {
  bucket = google_storage_bucket.batch.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runner.email}"
}

locals {
  batch_objects = "projects/_/buckets/${google_storage_bucket.batch.name}/objects"
  runner_batch_writes = {
    trees_create         = { role = "roles/storage.objectCreator", prefix = "sha256/" }
    jobs_scratch         = { role = "roles/storage.objectAdmin", prefix = "jobs/" }
    skill2env_generation = { role = "roles/storage.objectAdmin", prefix = "skill2env/generation/" }
    skill2env_validation = { role = "roles/storage.objectAdmin", prefix = "skill2env/validation/" }
  }
}

resource "google_storage_bucket_iam_member" "runner_batch_write" {
  for_each = local.runner_batch_writes
  bucket   = google_storage_bucket.batch.name
  role     = each.value.role
  member   = "serviceAccount:${google_service_account.runner.email}"
  condition {
    title      = "runner-${each.key}"
    expression = "resource.name.startsWith(\"${local.batch_objects}/${each.value.prefix}\")"
  }
}

resource "google_storage_bucket_iam_member" "worker_batch_bucket" {
  bucket = google_storage_bucket.batch.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.worker.email}"
}

# Task bundles live in the pre-existing CAS bucket; the VM reads them by digest.
data "google_storage_bucket" "cas" {
  name = "${var.project_id}-cas"
}

resource "google_storage_bucket_iam_member" "runner_cas_reader" {
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.runner.email}"
}

# U9: phase trees and the per-job wheels live in the CAS too. Creating under `sha256/`
# is all either account may do there; objectCreator cannot overwrite or delete.
locals {
  cas_trees = "resource.name.startsWith(\"projects/_/buckets/${data.google_storage_bucket.cas.name}/objects/sha256/\")"
}

resource "google_storage_bucket_iam_member" "runner_cas_trees" {
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.runner.email}"
  condition {
    title      = "runner-cas-trees"
    expression = local.cas_trees
  }
}

resource "google_storage_bucket_iam_member" "worker_cas_trees" {
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "worker-cas-trees"
    expression = local.cas_trees
  }
}

# The worker reads phase trees back from the CAS to ingest them.
resource "google_storage_bucket_iam_member" "worker_cas_read" {
  bucket = data.google_storage_bucket.cas.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.worker.email}"
}

# Late plugin-run outputs are removed after the worker confirms execution stopped.
resource "google_project_iam_custom_role" "plugin_run_cleanup" {
  project     = var.project_id
  role_id     = "gePluginRunCleanup"
  title       = "GE plugin run cleanup"
  permissions = ["storage.objects.delete"]
}

resource "google_storage_bucket_iam_member" "worker_plugin_run_cleanup" {
  bucket = data.google_storage_bucket.cas.name
  role   = google_project_iam_custom_role.plugin_run_cleanup.id
  member = "serviceAccount:${google_service_account.worker.email}"
  condition {
    title      = "worker-plugin-run-cleanup"
    expression = "resource.name.startsWith(\"projects/_/buckets/${data.google_storage_bucket.cas.name}/objects/plugin-runs/\")"
  }
}

# The worker deletes gateway call records (infra/litellm/gcp/call_records.tf) on request or
# expiry. The grant is here because Deploy's gateway job applies only its Cloud Run services.
resource "google_project_iam_custom_role" "call_record_deletion" {
  project     = var.project_id
  role_id     = "geGatewayCallRecordDeletion"
  title       = "GE gateway call record deletion"
  permissions = ["storage.objects.list", "storage.objects.delete"]
}

# Review (#3097), shown invalid: like the CAS grants above, this binds a bucket that
# exists before this root applies. infra/litellm/gcp creates it, and production's
# gateway already writes every call record to it.
resource "google_storage_bucket_iam_member" "worker_deletes_call_records" {
  bucket = "${var.project_id}-gateway-calls"
  role   = google_project_iam_custom_role.call_record_deletion.id
  member = "serviceAccount:${google_service_account.worker.email}"
}

# ------------------------------------------------------------ boot images --
# Batch jobs use an inline instance policy (machine type, spot, boot image are
# per job); Terraform only resolves the image families the runtime names.

data "google_compute_image" "boot" {
  family  = var.boot_image_family
  project = var.boot_image_project
}

data "google_compute_image" "dataset" {
  for_each = var.datasets
  family   = each.value.boot_image_family
  project  = coalesce(each.value.boot_image_project, var.project_id)
}

data "google_compute_image" "kernel" {
  for_each = var.kernel_boot_images
  family   = each.value.boot_image_family
  project  = coalesce(each.value.boot_image_project, var.project_id)
}

# Reserve-then-run (121): the worker holds one-VM reservations for seconds to
# minutes; a custom role keeps it to reservations only, not compute.admin.
resource "google_project_iam_custom_role" "reserver" {
  role_id = "geBatchReserver"
  title   = "GE Batch reserver"
  permissions = [
    "compute.reservations.create",
    "compute.reservations.delete",
    "compute.reservations.get",
    "compute.reservations.list",
    "compute.zoneOperations.get",
    # Eligibility reads for multi-region placement (KTD9).
    "compute.regions.get",
    "compute.regions.list",
    "compute.machineTypes.get",
    "compute.machineTypes.list",
    # GPU shapes: the offer check reads acceleratorTypes (job af97021a, 403 on nvidia-tesla-t4).
    "compute.acceleratorTypes.get",
    "compute.acceleratorTypes.list",
    # The project-wide CPUS_ALL_REGIONS cap every candidate draws on.
    "compute.projects.get",
  ]
}

resource "google_project_iam_member" "worker_reserver" {
  project = var.project_id
  role    = google_project_iam_custom_role.reserver.id
  member  = "serviceAccount:${google_service_account.worker.email}"
}

resource "google_artifact_registry_repository" "source_mirror" {
  location      = var.region
  repository_id = "ge-source-mirror"
  description   = "Digest-preserving Docker Hub source image cache for task builders"
  format        = "DOCKER"
  mode          = "REMOTE_REPOSITORY"
  labels        = local.labels
  remote_repository_config {
    docker_repository { public_repository = "DOCKER_HUB" }
  }
  depends_on = [google_project_service.apis]
}
