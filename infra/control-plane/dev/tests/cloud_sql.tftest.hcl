mock_provider "google" {}

run "dev_database_contract" {
  command = plan

  assert {
    condition     = module.ge_database.database_version == "POSTGRES_18"
    error_message = "GE dev must stay on PostgreSQL 18."
  }

  assert {
    condition     = module.ge_database.tier == "db-custom-2-8192"
    error_message = "GE dev must keep the approved 2 vCPU / 8 GiB starting tier."
  }

  assert {
    condition     = module.ge_database.initial_disk_size_gb == 20
    error_message = "GE dev must keep the approved 20 GiB starting disk."
  }

  assert {
    condition     = module.ge_database.availability_type == "ZONAL"
    error_message = "GE dev should not pay for regional HA until the production split."
  }

  assert {
    condition     = module.ge_database.instance_name == "ge-dev-pg"
    error_message = "GE must use its own instance, never the LiteLLM instance."
  }

  assert {
    condition     = module.ge_database.database_collation == "en_US.UTF8"
    error_message = "GE dev must use the libc collation compatible with the local GE source database."
  }
}
