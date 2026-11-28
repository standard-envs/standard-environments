mock_provider "google" {}

# Neutral kernel-requirement image mapping (ge-batch-kernel-6-12) without per-dataset drivers.
run "kernel_6_12_resolves_to_neutral_family_without_dataset_override" {
  command = plan

  assert {
    condition     = output.boot_image == "projects/batch-custom-image/global/images/family/batch-debian-12-official"
    error_message = "Default boot_image must stay batch-debian-12-official."
  }

  assert {
    condition     = output.kernel_boot_images["6.12"] == "projects/${var.project_id}/global/images/family/ge-batch-kernel-6-12"
    error_message = "kernel_boot_images[6.12] must point at projects/<project>/global/images/family/ge-batch-kernel-6-12."
  }

  assert {
    condition     = !contains(keys(output.dataset_boot_images), "frontiercs-2")
    error_message = "frontiercs-2 must be driven by task.toml host_kernel_min, not dataset_boot_images."
  }
}
