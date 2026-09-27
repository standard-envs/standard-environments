mock_provider "google" {}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
  }
}

override_resource {
  target          = module.ge_database.google_service_account.runtime
  override_during = plan
  values = {
    email = "ge-dev-runtime@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-runtime@test.iam.gserviceaccount.com"
  }
}

run "hosted_vm_is_off_by_default" {
  command = plan

  assert {
    condition     = length(google_compute_instance.hosted_vm) == 0 && length(google_compute_firewall.hosted_vm_web) == 0
    error_message = "A plan of this root must not create the hosted VM until hosted_vm_enabled is set."
  }
}

run "hosted_vm_security_contract" {
  command = plan

  variables {
    hosted_vm_enabled  = true
    hosted_vm_hostname = "ge.example.com"
  }

  assert {
    condition = alltrue([
      for rule in google_compute_firewall.hosted_vm_web :
      rule.source_ranges == toset(["0.0.0.0/0"]) && alltrue([
        for allow in rule.allow : allow.protocol == "tcp" && toset(allow.ports) == toset(["80", "443"])
      ])
    ])
    error_message = "The only public ports on the hosted VM are 80 and 443."
  }

  assert {
    condition = alltrue([
      for rule in google_compute_firewall.hosted_vm_iap_ssh :
      rule.source_ranges == toset(["35.235.240.0/20"]) && alltrue([
        for allow in rule.allow : toset(allow.ports) == toset(["22"])
      ])
    ])
    error_message = "SSH must be reachable only from Google's IAP forwarding range."
  }

  assert {
    condition     = google_compute_instance.hosted_vm["ge-dev-hosted"].service_account[0].email == "ge-dev-runtime@test.iam.gserviceaccount.com"
    error_message = "The VM runs as the GE runtime account, never the default compute account."
  }

  assert {
    condition     = google_compute_instance.hosted_vm["ge-dev-hosted"].machine_type == "e2-medium"
    error_message = "The hosted VM stays on the cheap e2-medium shape."
  }

  assert {
    condition     = google_compute_instance.hosted_vm["ge-dev-hosted"].metadata["enable-oslogin"] == "TRUE" && google_compute_instance.hosted_vm["ge-dev-hosted"].metadata["block-project-ssh-keys"] == "TRUE"
    error_message = "SSH goes through OS Login only."
  }

  assert {
    condition     = google_compute_disk_resource_policy_attachment.hosted_vm_data["ge-dev-hosted"].disk == google_compute_disk.hosted_vm_data["ge-dev-hosted"].name
    error_message = "The data disk holding Temporal and the key vault must have a snapshot schedule."
  }

  assert {
    condition = toset([
      for binding in google_secret_manager_secret_iam_member.hosted_vm_env : binding.role
    ]) == toset(["roles/secretmanager.secretAccessor"]) && length(google_secret_manager_secret_iam_member.hosted_vm_env) == 2
    error_message = "The runtime account reads the two named env secrets, and nothing project-wide."
  }

  assert {
    condition = alltrue([
      for binding in google_project_iam_member.hosted_vm_logs : binding.role == "roles/logging.logWriter"
    ])
    error_message = "The only project-wide grant the VM adds for the runtime account is log writing."
  }
}
