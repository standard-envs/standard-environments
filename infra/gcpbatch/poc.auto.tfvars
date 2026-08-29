project_id       = "general-envs-poc-20260824"
region           = "us-east1"
environment_name = "poc"
machine_type     = "e2-standard-4"
boot_disk_gb     = 100

datasets = {
  apex-agents = { boot_image_family = "ge-batch-apex-agents" }
  agencybench = { boot_image_family = "ge-batch-agencybench" }
  ace-food    = { boot_image_family = "ge-batch-ace-food" }
}
