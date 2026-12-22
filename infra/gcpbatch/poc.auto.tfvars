project_id       = "general-envs-poc-20260824"
region           = "us-east1"
environment_name = "poc"
machine_type     = "e2-standard-4"
boot_disk_gb     = 100

datasets = {
  apex-agents = { boot_image_family = "ge-batch-apex-agents" }
  agencybench = { boot_image_family = "ge-batch-agencybench" }
  ace-food    = { boot_image_family = "ge-batch-ace-food" }
  # Sysbox runtime (runtime: sysbox-runc); baked with scripts/bake_batch_boot_image.py --sysbox.
  # Terraform resolves each family, so the family must hold an image before an apply.
  benchmark-conversion = { boot_image_family = "ge-batch-benchmark-conversion" }
}

kernel_boot_images = {
  "6.12" = { boot_image_family = "ge-batch-kernel-6-12" }
}

# Every US region is a placement candidate (principal, 2026-09-03: "every single
# zone"); each gets a private subnet, router, and Cloud NAT on ge-batch-vpc.
regions = {
  us-east1    = { subnet_cidr = "10.121.0.0/20" }
  us-east4    = { subnet_cidr = "10.121.16.0/20" }
  us-central1 = { subnet_cidr = "10.121.32.0/20" }
  us-south1   = { subnet_cidr = "10.121.48.0/20" }
  us-east5    = { subnet_cidr = "10.121.64.0/20" }
  us-west1    = { subnet_cidr = "10.121.80.0/20" }
  us-west2    = { subnet_cidr = "10.121.96.0/20" }
  us-west3    = { subnet_cidr = "10.121.112.0/20" }
  us-west4    = { subnet_cidr = "10.121.128.0/20" }
}

# STA-325 step-2 canary (ADR-0036; principal, 2026-12-15): one job account and its jobs/<uuid>/ folder.
job_identity_canaries          = ["a6a6ce6d-d048-4194-a982-06a48f9a3c8a"]
retain_canary_job_objects_role = true

# Where the runner builder publishes batch-runner (infra/runner-builder/README.md).
runner_image_repositories = ["ge-runner-validate-output"]

# The runner signer on ge-dev-temporal consumes Cloud Build events (infra/runner-builder/README.md);
# without its subscription the current signer refuses to start (2026-12-18).
runner_build_event_instances = {
  ge-dev-temporal = {
    controller_service_account = "ge-runner-live-controller@general-envs-poc-20260824.iam.gserviceaccount.com"
    build_service_account      = "ge-runner-live-build@general-envs-poc-20260824.iam.gserviceaccount.com"
    deployment                 = "prod"
  }
}
