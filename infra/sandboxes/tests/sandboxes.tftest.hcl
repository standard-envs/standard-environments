mock_provider "google" {}

variables {
  sandbox_project_id  = "sandboxes-test"
  project_id          = "app-test"
  api_service_account = "api@app-test.iam.gserviceaccount.com"
}

override_resource {
  target          = google_service_account.launcher
  override_during = plan
  values = {
    email = "se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com"
    name  = "projects/sandboxes-test/serviceAccounts/se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.gateway
  override_during = plan
  values = {
    email = "se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com"
    name  = "projects/sandboxes-test/serviceAccounts/se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_project_iam_custom_role.launcher["read"]
  override_during = plan
  values          = { id = "projects/sandboxes-test/roles/read" }
}

override_resource {
  target          = google_project_iam_custom_role.launcher["write"]
  override_during = plan
  values          = { id = "projects/sandboxes-test/roles/write" }
}

override_resource {
  target          = google_project_iam_custom_role.launcher["network"]
  override_during = plan
  values          = { id = "projects/sandboxes-test/roles/network" }
}

override_resource {
  target          = google_project_iam_custom_role.bake_deployer["read"]
  override_during = plan
  values          = { id = "projects/sandboxes-test/roles/seSandboxHostBakeRead" }
}

override_resource {
  target          = google_project_iam_custom_role.bake_deployer["named"]
  override_during = plan
  values          = { id = "projects/sandboxes-test/roles/seSandboxHostBakeNamed" }
}

override_resource {
  target          = google_project_iam_custom_role.bake_recipes
  override_during = plan
  values          = { id = "projects/app-test/roles/seSandboxHostBakeRecipes" }
}

override_resource {
  target          = google_project_iam_custom_role.bake_sign_urls
  override_during = plan
  values          = { id = "projects/app-test/roles/seSandboxHostBakeSignUrls" }
}

override_resource {
  target          = google_compute_network.sandboxes
  override_during = plan
  values          = { id = "projects/sandboxes-test/global/networks/se-sandboxes" }
}

override_resource {
  target          = google_kms_key_ring.sandboxes
  override_during = plan
  values          = { id = "projects/app-test/locations/us-east1/keyRings/se-sandboxes" }
}

override_resource {
  target          = google_kms_crypto_key.ssh_ca
  override_during = plan
  values          = { id = "projects/app-test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca" }
}

override_resource {
  target          = google_logging_project_sink.sandbox_events
  override_during = plan
  values          = { writer_identity = "serviceAccount:service-sandbox-events@gcp-sa-logging.iam.gserviceaccount.com" }
}

override_resource {
  target          = google_logging_project_sink.sandbox_build_logs
  override_during = plan
  values          = { writer_identity = "serviceAccount:service-sandbox-build-logs@gcp-sa-logging.iam.gserviceaccount.com" }
}

override_resource {
  target          = google_secret_manager_secret.proxy_ca
  override_during = plan
  values          = { id = "projects/app-test/secrets/ge-sandbox-proxy-ca" }
}

# Every rule that lets anything in, so one opened to the internet or to another port fails.
run "only_the_gateway_subnet_reaches_a_sandbox_and_only_on_ssh" {
  command = plan

  assert {
    condition = toset([
      for name, rule in google_compute_firewall.rule :
      "${name}: ${join(" ", sort(rule.source_ranges))} to ${try(join(" ", sort(rule.target_tags)), "every machine")}, ${join(" ", [for a in rule.allow : "${a.protocol} ${try(join(" ", a.ports), "every port")}"])}"
      if rule.direction == "INGRESS" && length(rule.allow) > 0
      ]) == toset([
      "gateway-to-sandbox-ssh: 10.125.16.0/24 to sandbox, tcp 22",
      "sandbox-to-gateway: 10.125.0.0/20 to sandbox-gateway, tcp 8443 8444",
      "load-balancer-to-gateway: 130.211.0.0/22 35.191.0.0/16 to sandbox-gateway, tcp 8080",
      "admin-ssh-to-gateway: 35.235.240.0/20 to sandbox-gateway, tcp 22",
    ])
    error_message = "Inbound: SSH to a sandbox from the gateway subnet only, and the gateway's four ports from their own sources."
  }

  assert {
    condition = (
      google_compute_firewall.rule["deny-ingress"].priority == 1000
      && google_compute_firewall.rule["deny-ingress"].target_tags == null
      && google_compute_firewall.rule["deny-ingress"].source_ranges == toset(["0.0.0.0/0"])
      && one(google_compute_firewall.rule["deny-ingress"].deny).protocol == "all"
      && alltrue([for rule in google_compute_firewall.rule : rule.priority < 1000 if length(rule.allow) > 0])
    )
    error_message = "Everything else inbound is denied, on every machine in the network."
  }
}

run "a_sandbox_reaches_the_gateway_and_no_other_private_address" {
  command = plan

  assert {
    condition = toset([
      for name, rule in google_compute_firewall.rule :
      "${rule.priority} ${name}: ${try(join(" ", sort(rule.target_tags)), "every machine")} to ${join(" ", sort(rule.destination_ranges))}, ${join(" ", concat([for a in rule.allow : "allow ${a.protocol}"], [for d in rule.deny : "deny ${d.protocol}"]))}"
      if rule.direction == "EGRESS"
      ]) == toset([
      "800 deny-port-25: every machine to 0.0.0.0/0, deny tcp",
      "900 sandbox-to-gateway-subnet: sandbox to 10.125.16.0/24, allow all",
      "950 gateway-only: sandbox-gateway-only to 0.0.0.0/0, deny all",
      "960 private-ranges: sandbox to 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16, deny all",
    ])
    error_message = "Outbound: no port 25, then the gateway, then nothing for a gateway-only sandbox, then no private range."
  }
}

# Google lifts its own port 25 block for some projects, so ours is a rule of its own.
# The outbound table above pins which machines and where to; this pins the port and the order.
run "no_machine_sends_on_port_25" {
  command = plan

  assert {
    condition = (
      one(google_compute_firewall.rule["deny-port-25"].deny).ports == tolist(["25"])
      && alltrue([
        for rule in google_compute_firewall.rule : rule.priority > google_compute_firewall.rule["deny-port-25"].priority
        if rule.direction == "EGRESS" && length(rule.allow) > 0
      ])
    )
    error_message = "TCP 25 alone is denied, ahead of every rule that lets traffic out."
  }
}

run "the_network_has_two_subnets_with_no_ipv6" {
  command = plan

  assert {
    condition = (
      google_compute_network.sandboxes.auto_create_subnetworks == false
      && google_compute_subnetwork.vms.ip_cidr_range == "10.125.0.0/20"
      && google_compute_subnetwork.gateway.ip_cidr_range == "10.125.16.0/24"
      && google_compute_subnetwork.vms.stack_type == "IPV4_ONLY"
      && google_compute_subnetwork.gateway.stack_type == "IPV4_ONLY"
      && google_compute_subnetwork.gateway.private_ip_google_access == true
    )
    error_message = "Both subnets are IPv4 only: the firewall table lists no IPv6 rule."
  }

  assert {
    condition = (
      google_compute_subnetwork.vms.network == "projects/sandboxes-test/global/networks/se-sandboxes"
      && google_compute_subnetwork.gateway.network == "projects/sandboxes-test/global/networks/se-sandboxes"
      && alltrue([for rule in google_compute_firewall.rule : rule.network == "se-sandboxes"])
    )
    error_message = "Both subnets and every firewall rule are on the sandbox network."
  }
}

# The whole condition is compared, so a broader one that still names the prefix fails.
run "the_launcher_writes_only_to_its_own_names" {
  command = plan

  assert {
    condition = google_project_iam_member.launcher_writes.condition[0].expression == join(" || ", [
      "(resource.type == \"compute.googleapis.com/Disk\" && resource.name.extract(\"/disks/{name}\").startsWith(\"se-sbx-\"))",
      "(resource.type == \"compute.googleapis.com/Image\" && resource.name.extract(\"/images/{name}\").startsWith(\"se-sbx-\"))",
      "(resource.type == \"compute.googleapis.com/Instance\" && resource.name.extract(\"/instances/{name}\").startsWith(\"se-sbx-\"))",
    ])
    error_message = "The write role holds only on instances, disks and images named se-sbx-."
  }

  assert {
    condition = google_project_iam_custom_role.launcher["write"].permissions == toset([
      "compute.disks.create",
      "compute.disks.use",
      "compute.disks.useReadOnly",
      "compute.images.create",
      "compute.images.delete",
      "compute.instances.attachDisk",
      "compute.instances.create",
      "compute.instances.delete",
      "compute.instances.getGuestAttributes",
      "compute.instances.resume",
      "compute.instances.setLabels",
      "compute.instances.setMetadata",
      "compute.instances.setTags",
      "compute.instances.stop",
      "compute.instances.suspend",
    ])
    error_message = "The write role has exactly these rights, and never compute.instances.setServiceAccount."
  }
}

# These two roles are bound with no name condition, so a right to change anything fails here.
run "the_launcher_only_reads_and_uses_the_vm_subnet_elsewhere" {
  command = plan

  assert {
    condition = google_project_iam_custom_role.launcher["read"].permissions == toset([
      "compute.disks.get",
      "compute.globalOperations.get",
      "compute.images.get",
      "compute.images.getFromFamily",
      "compute.images.list",
      "compute.images.useReadOnly",
      "compute.instances.get",
      "compute.instances.list",
      "compute.zoneOperations.get",
      "monitoring.timeSeries.list",
    ])
    error_message = "Project wide, the launcher reads and uses images, and changes nothing."
  }

  assert {
    condition     = google_project_iam_custom_role.launcher["network"].permissions == toset(["compute.subnetworks.use", "compute.subnetworks.useExternalIp"])
    error_message = "The network role only places a machine on a subnet."
  }
}

run "the_host_bake_manages_only_bake_names_without_the_gateway" {
  command = plan

  variables {
    gateway_enabled = false
  }

  assert {
    condition = (
      google_project_iam_custom_role.bake_deployer["read"].project == "sandboxes-test"
      && google_project_iam_custom_role.bake_deployer["read"].permissions == toset([
        "compute.globalOperations.get",
        "compute.images.getFromFamily",
        "compute.zoneOperations.get",
      ])
      && length(google_project_iam_member.deployer_bake_reads.condition) == 0
      && google_project_iam_member.baker_reads.project == "sandboxes-test"
      && google_project_iam_member.baker_reads.role == google_project_iam_custom_role.bake_deployer["read"].id
      && google_project_iam_member.baker_reads.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
      && length(google_project_iam_member.baker_reads.condition) == 0
    )
    error_message = "Without a gateway, both the deployer and baker have project-wide family and operation reads and cannot list customer VMs."
  }

  assert {
    condition = google_project_iam_custom_role.bake_deployer["named"].permissions == toset([
      "compute.disks.create",
      "compute.disks.delete",
      "compute.disks.use",
      "compute.disks.useReadOnly",
      "compute.images.create",
      "compute.images.get",
      "compute.images.update",
      "compute.instances.create",
      "compute.instances.delete",
      "compute.instances.get",
      "compute.instances.getGuestAttributes",
      "compute.instances.setLabels",
      "compute.instances.setMetadata",
      "compute.instances.setTags",
      "compute.instances.stop",
    ])
    error_message = "The host bake role manages only bake VMs/disks and automated image create/get/update, with no images.delete."
  }

  assert {
    condition = (
      google_project_iam_member.deployer_bake_named.condition[0].expression == join(" || ", [
        "(resource.type == \"compute.googleapis.com/Disk\" && resource.name.extract(\"/disks/{name}\").startsWith(\"se-sbx-bake-\"))",
        "(resource.type == \"compute.googleapis.com/Image\" && resource.name.extract(\"/images/{name}\").startsWith(\"sandbox-base-auto-\"))",
        "(resource.type == \"compute.googleapis.com/Instance\" && resource.name.extract(\"/instances/{name}\").startsWith(\"se-sbx-bake-\"))",
      ])
      && google_project_iam_member.baker_named.project == "sandboxes-test"
      && google_project_iam_member.baker_named.role == google_project_iam_custom_role.bake_deployer["named"].id
      && google_project_iam_member.baker_named.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
      && google_project_iam_member.baker_named.condition[0].expression == google_project_iam_member.deployer_bake_named.condition[0].expression
      && google_compute_subnetwork_iam_member.baker_network.subnetwork == "se-sandboxes-vms"
      && google_compute_subnetwork_iam_member.baker_network.role == google_project_iam_custom_role.launcher["network"].id
      && google_compute_subnetwork_iam_member.baker_network.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
    )
    error_message = "Both type and name must match a bake disk, bake VM or automated image for both deployer and baker, and the baker uses only the vms subnet."
  }
}

run "the_host_bake_manages_recipes_and_signs_with_its_own_identity" {
  command = plan

  assert {
    condition = (
      google_project_iam_custom_role.bake_recipes.project == "app-test"
      && google_project_iam_custom_role.bake_recipes.permissions == toset(["storage.objects.create", "storage.objects.get", "storage.objects.delete"])
      && google_storage_bucket_iam_member.deployer_bake_recipes.condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/app-test-sandbox-outputs/objects/bake/\")"
      && google_storage_bucket_iam_member.baker_recipes.bucket == "app-test-sandbox-outputs"
      && google_storage_bucket_iam_member.baker_recipes.role == google_project_iam_custom_role.bake_recipes.id
      && google_storage_bucket_iam_member.baker_recipes.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
      && google_storage_bucket_iam_member.baker_recipes.condition[0].expression == google_storage_bucket_iam_member.deployer_bake_recipes.condition[0].expression
    )
    error_message = "Both deployer and baker can upload, read and delete recipes under bake/ without listing or accessing other objects."
  }

  assert {
    condition = (
      google_project_iam_custom_role.bake_sign_urls.project == "app-test"
      && google_project_iam_custom_role.bake_sign_urls.permissions == toset(["iam.serviceAccounts.signBlob"])
      && google_service_account_iam_member.baker_signs_urls.service_account_id == "projects/app-test/serviceAccounts/sandbox-baker@app-test.iam.gserviceaccount.com"
      && google_service_account_iam_member.baker_signs_urls.role == google_project_iam_custom_role.bake_sign_urls.id
      && google_service_account_iam_member.baker_signs_urls.member == "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com"
      && !contains(keys(google_service_account_iam_member.launcher_token_creators), "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com")
    )
    error_message = "Signing a bake recipe URL grants signBlob only on the baker's own account, with no launcher impersonation."
  }
}

# Every grant, whole, so a wrong role, member or target fails. A new grant gets a row here.
run "each_grant_has_its_role_member_and_target" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = toset(concat(
      [for g in google_service_account_iam_member.launcher_token_creators : "${g.member} ${g.role} on ${g.service_account_id}"],
      [
        for g in concat([
          google_project_iam_member.launcher_reads,
          google_project_iam_member.launcher_writes,
          google_project_iam_member.deployer_bake_reads,
          google_project_iam_member.deployer_bake_named,
          google_project_iam_member.baker_reads,
          google_project_iam_member.baker_named,
        ], values(google_project_iam_member.gateway)) :
        "${g.member} ${g.role} on ${g.project}, ${try(g.condition[0].title, "no condition")}"
      ],
      [for g in [google_service_account_iam_member.deployer_bake_signs_urls, google_service_account_iam_member.baker_signs_urls] : "${g.member} ${g.role} on ${g.service_account_id}"],
      [for g in [google_compute_subnetwork_iam_member.launcher_network, google_compute_subnetwork_iam_member.deployer_bake_network, google_compute_subnetwork_iam_member.baker_network] : "${g.member} ${g.role} on ${g.region} ${g.subnetwork}"],
      [for g in [google_storage_bucket_iam_member.launcher_outputs, google_storage_bucket_iam_member.api_sandbox_secrets] : "${g.member} ${g.role} on ${g.bucket}"],
      [for g in [google_storage_bucket_iam_member.deployer_bake_recipes, google_storage_bucket_iam_member.baker_recipes] : "${g.member} ${g.role} on ${g.bucket}, ${g.condition[0].title}"],
      [for g in [google_artifact_registry_repository_iam_member.gateway_pull] : "${g.member} ${g.role} on ${g.project} ${g.location} ${g.repository}"],
      [for g in [google_kms_crypto_key_iam_member.api_signs, google_kms_crypto_key_iam_member.deployer_reads_ssh_ca, google_kms_crypto_key_iam_member.baker_reads_ssh_ca] : "${g.member} ${g.role} on ${g.crypto_key_id}"],
      [for g in [google_secret_manager_secret_iam_member.gateway_proxy_ca] : "${g.member} ${g.role} on projects/${g.project}/secrets/${g.secret_id}"],
      [for g in [google_pubsub_topic_iam_member.sink_publishes_sandbox_events] : "${g.member} ${g.role} on ${g.topic}"],
      [for g in google_pubsub_subscription_iam_member.launcher_reads_sandbox_events : "${g.member} ${g.role} on ${g.subscription}"],
      [for g in [google_pubsub_subscription_iam_member.deployer_reads_bake_events, google_pubsub_subscription_iam_member.baker_reads_bake_events] : "${g.member} ${g.role} on ${g.subscription}"],
      [for g in [google_pubsub_topic_iam_member.sink_publishes_sandbox_build_logs] : "${g.member} ${g.role} on ${g.topic}"],
      [for g in google_pubsub_subscription_iam_member.launcher_reads_sandbox_build_logs : "${g.member} ${g.role} on ${g.subscription}"],
      )) == toset([
      "serviceAccount:api@app-test.iam.gserviceaccount.com roles/iam.serviceAccountTokenCreator on projects/sandboxes-test/serviceAccounts/se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com",
      "user:operator@example.com roles/iam.serviceAccountTokenCreator on projects/sandboxes-test/serviceAccounts/se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com projects/sandboxes-test/roles/read on sandboxes-test, no condition",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com projects/sandboxes-test/roles/write on sandboxes-test, se-sbx-names-only",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com projects/sandboxes-test/roles/network on us-east1 se-sandboxes-vms",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/seSandboxHostBakeRead on sandboxes-test, no condition",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/seSandboxHostBakeNamed on sandboxes-test, sandbox-host-bake-names-only",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com projects/app-test/roles/seSandboxHostBakeSignUrls on projects/app-test/serviceAccounts/deployer@app-test.iam.gserviceaccount.com",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/network on us-east1 se-sandboxes-vms",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com projects/app-test/roles/seSandboxHostBakeRecipes on app-test-sandbox-outputs, sandbox-host-bake-recipes-only",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com roles/cloudkms.publicKeyViewer on projects/app-test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca",
      "serviceAccount:deployer@app-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-host-bake-events",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/seSandboxHostBakeRead on sandboxes-test, no condition",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/seSandboxHostBakeNamed on sandboxes-test, sandbox-host-bake-names-only",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com projects/app-test/roles/seSandboxHostBakeSignUrls on projects/app-test/serviceAccounts/sandbox-baker@app-test.iam.gserviceaccount.com",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com projects/sandboxes-test/roles/network on us-east1 se-sandboxes-vms",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com projects/app-test/roles/seSandboxHostBakeRecipes on app-test-sandbox-outputs, sandbox-host-bake-recipes-only",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com roles/cloudkms.publicKeyViewer on projects/app-test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca",
      "serviceAccount:sandbox-baker@app-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-host-bake-events",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com roles/storage.objectAdmin on app-test-sandbox-outputs",
      "serviceAccount:api@app-test.iam.gserviceaccount.com roles/storage.objectAdmin on app-test-sandbox-secrets",
      "serviceAccount:se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com roles/logging.logWriter on sandboxes-test, no condition",
      "serviceAccount:se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com roles/monitoring.metricWriter on sandboxes-test, no condition",
      "serviceAccount:se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com roles/artifactregistry.reader on app-test us-east1 sandbox-gateway",
      "serviceAccount:api@app-test.iam.gserviceaccount.com roles/cloudkms.signerVerifier on projects/app-test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca",
      "serviceAccount:se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com roles/secretmanager.secretAccessor on projects/app-test/secrets/ge-sandbox-proxy-ca",
      "serviceAccount:service-sandbox-events@gcp-sa-logging.iam.gserviceaccount.com roles/pubsub.publisher on se-sandbox-events",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-events-prod",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-events-staging",
      "serviceAccount:service-sandbox-build-logs@gcp-sa-logging.iam.gserviceaccount.com roles/pubsub.publisher on se-sandbox-build-logs",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-build-logs-prod",
      "serviceAccount:se-sandbox-launcher@sandboxes-test.iam.gserviceaccount.com roles/pubsub.subscriber on se-sandbox-build-logs-staging",
    ])
    error_message = "Each grant gives one role, to one member, on one target: the table above."
  }
}

run "the_ssh_key_only_signs" {
  command = plan

  assert {
    condition = (
      google_kms_crypto_key.ssh_ca.purpose == "ASYMMETRIC_SIGN"
      && google_kms_crypto_key.ssh_ca.version_template[0].algorithm == "EC_SIGN_P384_SHA384"
      && google_kms_crypto_key.ssh_ca.key_ring == "projects/app-test/locations/us-east1/keyRings/se-sandboxes"
    )
    error_message = "ssh-ca is a P-384 signing key on the sandboxes' own ring."
  }

  assert {
    condition     = output.ssh_ca_key_version == "projects/app-test/locations/us-east1/keyRings/se-sandboxes/cryptoKeys/ssh-ca/cryptoKeyVersions/1"
    error_message = "The output names the key's version, which signing calls need, not the key."
  }
}

run "saved_outputs_are_private_and_never_expire" {
  command = plan

  assert {
    condition = (
      google_storage_bucket.outputs.uniform_bucket_level_access == true
      && google_storage_bucket.outputs.public_access_prevention == "enforced"
      && length(google_storage_bucket.outputs.lifecycle_rule) == 0
    )
    error_message = "A customer's saved files are never public and never deleted by age."
  }
}

run "sandbox_secrets_are_private_never_expire_and_leave_no_copy" {
  command = plan

  assert {
    condition = (
      google_storage_bucket.sandbox_secrets.uniform_bucket_level_access == true
      && google_storage_bucket.sandbox_secrets.public_access_prevention == "enforced"
      && length(google_storage_bucket.sandbox_secrets.lifecycle_rule) == 0
      && google_storage_bucket.sandbox_secrets.name == "app-test-sandbox-secrets"
    )
    error_message = "A customer's sandbox secrets are never public and never deleted by age."
  }

  assert {
    condition = (
      google_storage_bucket.sandbox_secrets.versioning[0].enabled == false
      && google_storage_bucket.sandbox_secrets.soft_delete_policy[0].retention_duration_seconds == 0
    )
    error_message = "A revoked or replaced secret leaves no old version and no soft-deleted copy."
  }
}

run "what_must_outlive_the_sandbox_project_is_in_the_apps" {
  command = plan

  assert {
    condition = (
      google_kms_key_ring.sandboxes.project == "app-test"
      && google_storage_bucket.outputs.project == "app-test"
      && google_storage_bucket.outputs.name == "app-test-sandbox-outputs"
      && google_storage_bucket.sandbox_secrets.project == "app-test"
      && google_storage_bucket.sandbox_secrets.name == "app-test-sandbox-secrets"
      && output.sandbox_secrets_bucket == "app-test-sandbox-secrets"
      && google_artifact_registry_repository.gateway.project == "app-test"
      && google_secret_manager_secret.proxy_ca.project == "app-test"
    )
    error_message = "The key, the buckets, the proxy CA secret and the gateway's images stay when the sandbox project is suspended."
  }
}

run "each_project_has_the_services_its_own_resources_need" {
  command = plan

  variables {
    gateway_enabled = false
  }

  assert {
    condition = toset([for api in google_project_service.apis : "${api.project} ${api.service}"]) == toset([
      "app-test artifactregistry.googleapis.com",
      "app-test cloudkms.googleapis.com",
      "app-test iamcredentials.googleapis.com",
      "app-test secretmanager.googleapis.com",
      "app-test storage.googleapis.com",
      "sandboxes-test compute.googleapis.com",
      "sandboxes-test iam.googleapis.com",
      "sandboxes-test iamcredentials.googleapis.com",
      "sandboxes-test logging.googleapis.com",
      "sandboxes-test monitoring.googleapis.com",
      "sandboxes-test pubsub.googleapis.com",
    ])
    error_message = "Each service is on in the project whose resources use it."
  }
}

run "one_project_for_both_plans_each_service_once" {
  command = plan

  variables {
    sandbox_project_id = "app-test"
    gateway_enabled    = false
  }

  assert {
    condition = toset([for api in google_project_service.apis : "${api.project} ${api.service}"]) == toset([
      "app-test artifactregistry.googleapis.com",
      "app-test cloudkms.googleapis.com",
      "app-test compute.googleapis.com",
      "app-test iam.googleapis.com",
      "app-test iamcredentials.googleapis.com",
      "app-test logging.googleapis.com",
      "app-test monitoring.googleapis.com",
      "app-test pubsub.googleapis.com",
      "app-test secretmanager.googleapis.com",
      "app-test storage.googleapis.com",
    ]) && length(google_project_service.apis) == 10
    error_message = "With one project for both, no service is enabled twice."
  }
}

run "gateway_off_creates_no_gateway_machine_resource_or_deployer_grant" {
  command = plan

  variables {
    gateway_enabled = false
  }

  assert {
    condition = (
      length(google_compute_instance_template.gateway) == 0
      && length(google_compute_instance_group.gateway) == 0
      && length(google_compute_health_check.gateway) == 0
      && length(google_compute_backend_service.gateway) == 0
      && length(google_compute_global_address.gateway) == 0
      && length(google_certificate_manager_certificate.gateway) == 0
      && length(google_certificate_manager_certificate_map.gateway) == 0
      && length(google_certificate_manager_certificate_map_entry.gateway) == 0
      && length(google_compute_url_map.gateway) == 0
      && length(google_compute_target_https_proxy.gateway) == 0
      && length(google_compute_global_forwarding_rule.gateway) == 0
      && length(google_dns_managed_zone.sandboxes_internal) == 0
      && length(google_dns_record_set.gateway) == 0
      && length(google_project_iam_custom_role.gateway_deployer) == 0
      && length(google_project_iam_member.deployer_gateway_reads) == 0
      && length(google_project_iam_member.deployer_gateway_writes) == 0
      && length(google_compute_instance_template_iam_member.deployer_gateway_template) == 0
      && length(google_compute_subnetwork_iam_member.deployer_gateway_network) == 0
      && length(google_dns_managed_zone_iam_member.deployer_gateway_dns) == 0
      && length(google_service_account_iam_member.deployer_acts_as_gateway) == 0
      && length(google_project_iam_member.deployer_gateway_iap) == 0
      && google_secret_manager_secret.proxy_ca.secret_id == "ge-sandbox-proxy-ca"
      && google_secret_manager_secret_iam_member.gateway_proxy_ca.member == "serviceAccount:se-sandbox-gateway@sandboxes-test.iam.gserviceaccount.com"
      && output.proxy_ca_secret == "projects/app-test/secrets/ge-sandbox-proxy-ca"
      && output.gateway_public_address == null
      && output.gateway_instance_group == null
    )
    error_message = "With gateway_enabled false, the proxy CA secret exists but no gateway machine resource, service or deployer grant is planned."
  }
}

run "gateway_enabled_plans_lb_dns_startup_and_scoped_deployer_grants" {
  command = plan

  variables {
    gateway_enabled  = true
    gateway_domain   = "gw.example.com"
    gateway_audience = "https://app.example.com"
  }

  override_resource {
    target          = google_compute_instance_template.gateway["enabled"]
    override_during = plan
    values          = { name = "se-gateway-tpl-1" }
  }

  override_resource {
    target          = google_compute_instance_group.gateway["enabled"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/zones/us-east1-b/instanceGroups/se-gateway-us-east1-b" }
  }

  override_resource {
    target          = google_dns_managed_zone.sandboxes_internal["enabled"]
    override_during = plan
    values          = { name = "se-sandboxes-internal" }
  }

  override_resource {
    target          = google_compute_global_address.gateway["enabled"]
    override_during = plan
    values          = { address = "203.0.113.10", id = "projects/sandboxes-test/global/addresses/se-gateway-public-ip" }
  }

  override_resource {
    target          = google_project_iam_custom_role.gateway_deployer["read"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/roles/seSandboxGatewayRead" }
  }

  override_resource {
    target          = google_project_iam_custom_role.gateway_deployer["write"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/roles/seSandboxGatewayWrite" }
  }

  override_resource {
    target          = google_project_iam_custom_role.gateway_deployer["template"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/roles/seSandboxGatewayTemplate" }
  }

  override_resource {
    target          = google_project_iam_custom_role.gateway_deployer["network"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/roles/seSandboxGatewayNetwork" }
  }

  override_resource {
    target          = google_project_iam_custom_role.gateway_deployer["dns"]
    override_during = plan
    values          = { id = "projects/sandboxes-test/roles/seSandboxGatewayDns" }
  }

  assert {
    condition = (
      google_compute_backend_service.gateway["enabled"].timeout_sec == 86400
      && google_compute_health_check.gateway["enabled"].http_health_check[0].request_path == "/healthz"
      && google_compute_health_check.gateway["enabled"].http_health_check[0].port == 8080
      && google_certificate_manager_certificate_map_entry.gateway["enabled"].hostname == "gw.example.com"
      && google_dns_record_set.gateway["enabled"].name == "gateway.se-sandboxes.internal."
      && google_dns_record_set.gateway["enabled"].ttl == 30
      && output.gateway_public_address == "203.0.113.10"
      && output.gateway_internal_address == "gateway.se-sandboxes.internal:8443"
      && keys(google_compute_instance_group.gateway) == ["enabled"]
      && google_compute_instance_group.gateway["enabled"].zone == "us-east1-b"
      && output.gateway_instance_group == "se-gateway-us-east1-b"
      && length(google_compute_backend_service.gateway["enabled"].backend) == 1
    )
    error_message = "Gateway backend waits 24 hours, health-checks /healthz:8080 and publishes private DNS TTL 30."
  }

  assert {
    condition = (
      strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "--network host")
      # On Debian 12, SuccessAction=poweroff powered the VM off at its first restart on exit 1.
      && !strcontains(split("sandbox-gateway.service <<UNIT", google_compute_instance_template.gateway["enabled"].metadata["startup-script"])[1], "SuccessAction=")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "ExecStop=-/usr/bin/docker stop sandbox-gateway")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "ExecStopPost=/usr/local/bin/sandbox-gateway-post-stop")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "SERVICE_RESULT")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "systemctl --no-block poweroff")
      && startswith(google_compute_instance_template.gateway["enabled"].name_prefix, "se-gateway-")
      && google_compute_instance_template.gateway["enabled"].machine_type == "e2-small"
      && google_compute_instance_template.gateway["enabled"].metadata["se-gateway-audience"] == "https://app.example.com"
      && google_compute_instance_template.gateway["enabled"].metadata["se-gateway-proxy-control-port"] == "8082"
      && alltrue([for flag in [
        "Before=docker.service sandbox-gateway-proxy.service",
        "Requires=docker.service se-gateway-proxy-firewall.service",
        "--user 65532:65532", "--user 65533:65533", "--cap-drop=ALL",
        "--security-opt=no-new-privileges:true", "--read-only",
      ] : strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], flag)])
      && google_compute_instance_template.gateway["enabled"].metadata["se-gateway-proxy-port"] == "8444"
      && google_compute_instance_template.gateway["enabled"].metadata["se-gateway-proxy-ca-secret"] == "projects/app-test/secrets/ge-sandbox-proxy-ca"
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "proxy_port=\"$(metadata se-gateway-proxy-port)\"")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "GE_SANDBOX_GATEWAY_PROXY_PORT=$${proxy_port:?missing se-gateway-proxy-port}")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "proxy_ca_secret=\"$(metadata se-gateway-proxy-ca-secret)\"")
      && strcontains(google_compute_instance_template.gateway["enabled"].metadata["startup-script"], "GE_SANDBOX_PROXY_CA_SECRET=$${proxy_ca_secret:?missing se-gateway-proxy-ca-secret}")
    )
    error_message = "Gateway template uses se-gateway- prefix, host networking, no SuccessAction=, guarded ExecStop, ExecStopPost poweroff on success only, and passes the proxy CA secret from metadata to the container."
  }

  assert {
    condition = (
      google_project_iam_member.deployer_gateway_writes["enabled"].condition[0].expression == join(" || ", [
        "(resource.type == \"compute.googleapis.com/Disk\" && resource.name.extract(\"/disks/{name}\").startsWith(\"se-gateway-\"))",
        "(resource.type == \"compute.googleapis.com/Instance\" && resource.name.extract(\"/instances/{name}\").startsWith(\"se-gateway-\"))",
      ])
      && contains(google_project_iam_custom_role.gateway_deployer["write"].permissions, "compute.instances.setServiceAccount")
    )
    error_message = "Deployer write rights hold only on se-gateway- instances and disks and include setServiceAccount."
  }

  assert {
    condition = (
      google_project_iam_member.deployer_gateway_writes["enabled"].project == "sandboxes-test"
      && google_project_iam_member.deployer_gateway_writes["enabled"].member == "serviceAccount:deployer@app-test.iam.gserviceaccount.com"
      && google_project_iam_member.deployer_gateway_writes["enabled"].role == "projects/sandboxes-test/roles/seSandboxGatewayWrite"
      && contains(google_project_iam_custom_role.gateway_deployer["write"].permissions, "compute.instances.getIamPolicy")
      && contains(google_project_iam_custom_role.gateway_deployer["write"].permissions, "compute.instances.setIamPolicy")
    )
    error_message = "The deployer needs both instance IAM permissions in the name-scoped gateway write role."
  }

  assert {
    condition = (
      google_compute_instance_template.gateway["enabled"].tags == toset(["sandbox-gateway"])
      && google_compute_instance_template.gateway["enabled"].metadata["enable-oslogin"] == "TRUE"
      && google_project_iam_member.deployer_gateway_iap["enabled"].condition[0].expression == "resource.type == \"iap.googleapis.com/TunnelInstance\" && destination.port == 22"
      && contains(google_project_iam_custom_role.gateway_deployer["read"].permissions, "compute.projects.get")
    )
    error_message = "The gateway needs its IAP firewall tag and OS Login, and the deployer needs IAP on TunnelInstance port 22 and compute.projects.get."
  }

  assert {
    condition = (
      google_compute_instance_template_iam_member.deployer_gateway_template["enabled"].name == "se-gateway-tpl-1"
      && google_compute_subnetwork_iam_member.deployer_gateway_network["enabled"].subnetwork == "se-sandboxes-gateway"
      && google_dns_managed_zone_iam_member.deployer_gateway_dns["enabled"].managed_zone == "se-sandboxes-internal"
      && google_service_account_iam_member.deployer_acts_as_gateway["enabled"].role == "roles/iam.serviceAccountUser"
      && length(setsubtract(toset([
        "sandboxes-test certificatemanager.googleapis.com",
        "sandboxes-test dns.googleapis.com",
        "sandboxes-test iap.googleapis.com",
      ]), toset([for api in google_project_service.apis : "${api.project} ${api.service}"]))) == 0
    )
    error_message = "Deployer template, network and DNS grants are scoped to the gateway resources, and the three APIs are enabled."
  }
}

run "gateway_zone_must_belong_to_region" {
  command = plan

  variables {
    gateway_enabled  = true
    gateway_domain   = "gw.example.com"
    gateway_audience = "https://app.example.com"
    gateway_zone     = "us-west1-a"
  }

  expect_failures = [google_compute_instance_group.gateway]
}
