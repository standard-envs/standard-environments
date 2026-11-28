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

# Who may act as the Batch worker besides the main VM: the operator's laptop worker.
batch_worker_token_creators = ["user:davidbzyk@gmail.com"]
