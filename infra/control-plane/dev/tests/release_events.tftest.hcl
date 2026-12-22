mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_data {
  target = data.google_storage_project_service_account.release
  values = {
    email_address = "service-123@gs-project-accounts.iam.gserviceaccount.com"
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

override_resource {
  target          = google_service_account.deployer
  override_during = plan
  values = {
    email = "ge-dev-deployer@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-deployer@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_service_account.zero
  override_during = plan
  values = {
    email = "ge-dev-zero@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-zero@test.iam.gserviceaccount.com"
  }
}

override_resource {
  target          = google_pubsub_topic.release_reports["main"]
  override_during = plan
  values = {
    id = "projects/test/topics/ge-dev-main-release-reports"
  }
}

override_resource {
  target          = google_pubsub_subscription.release_reports["main"]
  override_during = plan
  values = {
    id = "projects/test/subscriptions/ge-dev-main-release-reports"
  }
}

override_resource {
  target          = google_pubsub_subscription.release_changes["main"]
  override_during = plan
  values = {
    id = "projects/test/subscriptions/ge-dev-main-release-changes"
  }
}

override_resource {
  target          = google_pubsub_topic.release_reports["zero"]
  override_during = plan
  values = {
    id = "projects/test/topics/ge-dev-zero-release-reports"
  }
}

override_resource {
  target          = google_pubsub_subscription.release_reports["zero"]
  override_during = plan
  values = {
    id = "projects/test/subscriptions/ge-dev-zero-release-reports"
  }
}

override_resource {
  target          = google_pubsub_subscription.release_changes["zero"]
  override_during = plan
  values = {
    id = "projects/test/subscriptions/ge-dev-zero-release-changes"
  }
}

run "release_events_follow_the_vms" {
  command = plan
  variables {
    main_vm_enabled = false
    zero_enabled    = false
  }
  assert {
    condition     = length(google_storage_notification.release_objects) == 0 && length(google_pubsub_subscription.release_changes) == 0 && length(google_pubsub_subscription.release_reports) == 0
    error_message = "With no main VM there is no release bucket to watch and nothing to wake."
  }
}

run "release_events_contract" {
  command = plan
  variables {
    main_vm_enabled = true
    zero_enabled    = true
    zero_image      = "us-east1-docker.pkg.dev/test/ge/zero@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  }
  assert {
    condition = (
      google_storage_notification.release_objects["ge-dev-main"].bucket == "${var.project_id}-main-vm-release"
      && google_storage_notification.release_objects["ge-dev-main"].event_types == toset(["OBJECT_FINALIZE"])
      && google_storage_notification.release_objects["ge-dev-main"].payload_format == "JSON_API_V1"
    )
    error_message = "Every finished write to the release bucket is announced, in the JSON API shape the agents ignore."
  }
  assert {
    condition     = google_pubsub_topic_iam_member.gcs_publishes_release_changes["ge-dev-main"].member == "serviceAccount:service-123@gs-project-accounts.iam.gserviceaccount.com"
    error_message = "Cloud Storage publishes the bucket's notifications as the project's storage service agent."
  }
  assert {
    condition = alltrue([for vm, object in { main = "release.json", zero = "zero.json" } : (
      google_pubsub_subscription.release_changes[vm].name == "ge-dev-${vm}-release-changes"
      && google_pubsub_subscription.release_changes[vm].filter == "attributes.objectId = \"${object}\""
      && google_pubsub_subscription.release_changes[vm].message_retention_duration == "604800s"
    )])
    error_message = "Each VM is woken by its own object only, and a wake that lands while its agent is down waits."
  }
  assert {
    condition = alltrue([for vm, member in { main = "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com", zero = "serviceAccount:ge-dev-zero@test.iam.gserviceaccount.com" } : (
      google_pubsub_subscription_iam_member.vm_reads_release_changes[vm].subscription == "ge-dev-${vm}-release-changes"
      && google_pubsub_subscription_iam_member.vm_reads_release_changes[vm].role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.vm_reads_release_changes[vm].member == member
    )])
    error_message = "Each VM pulls its own wake as its own account."
  }
  assert {
    condition = alltrue([for vm, member in { main = "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com", zero = "serviceAccount:ge-dev-zero@test.iam.gserviceaccount.com" } : (
      google_pubsub_topic.release_reports[vm].name == "ge-dev-${vm}-release-reports"
      && google_pubsub_topic_iam_member.vm_reports_release[vm].topic == "ge-dev-${vm}-release-reports"
      && google_pubsub_topic_iam_member.vm_reports_release[vm].role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.vm_reports_release[vm].member == member
    )]) && length(google_pubsub_topic_iam_member.vm_reports_release) == 2
    error_message = "Each VM publishes only to its own report topic, so neither can send the other's report."
  }
  assert {
    condition = alltrue([for vm in ["main", "zero"] : (
      google_pubsub_subscription.release_reports[vm].name == "ge-dev-${vm}-release-reports"
      && google_pubsub_subscription.release_reports[vm].filter == null
      && google_pubsub_subscription.release_reports[vm].message_retention_duration == "604800s"
      && google_pubsub_subscription_iam_member.release_reports_readers[vm].subscription == "ge-dev-${vm}-release-reports"
      && google_pubsub_subscription_iam_member.release_reports_readers[vm].role == "roles/pubsub.subscriber"
      && google_pubsub_subscription_iam_member.release_reports_readers[vm].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
    )]) && length(google_pubsub_subscription_iam_member.release_reports_readers) == 2
    error_message = "Deploy alone reads a VM's reports; no other waiter shares its subscription."
  }
  assert {
    condition = alltrue([for vm in ["main", "zero"] : (
      google_pubsub_subscription.release_reports[vm].topic == "projects/test/topics/ge-dev-${vm}-release-reports"
    )])
    error_message = "Deploy waits on each VM's own report topic."
  }
  assert {
    condition = alltrue([for vm, metadata in {
      main = google_compute_instance.main_vm["ge-dev-main"].metadata
      zero = google_compute_instance.zero["ge-dev-zero"].metadata
      } : (
      metadata["ge-release-changes"] == "projects/test/subscriptions/ge-dev-${vm}-release-changes"
      && metadata["ge-release-reports"] == "projects/test/subscriptions/ge-dev-${vm}-release-reports"
      && metadata["ge-release-report-topic"] == "projects/test/topics/ge-dev-${vm}-release-reports"
    )])
    error_message = "Each VM's metadata names its own wake, its own report topic and the subscription Deploy reads."
  }
}
