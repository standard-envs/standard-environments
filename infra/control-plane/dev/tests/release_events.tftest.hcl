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
    condition = (
      google_pubsub_subscription.release_changes["main"].filter == "attributes.objectId = \"release.json\""
      && google_pubsub_subscription.release_changes["zero"].filter == "attributes.objectId = \"zero.json\""
      && google_pubsub_subscription.release_changes["zero"].message_retention_duration == "604800s"
    )
    error_message = "Each VM is woken by its own object only, and a wake that lands while its agent is down waits."
  }
  assert {
    condition = (
      google_pubsub_subscription_iam_member.vm_reads_release_changes["main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.vm_reads_release_changes["zero"].role == "roles/pubsub.subscriber"
      && google_pubsub_topic_iam_member.vm_reports_release["zero"].role == "roles/pubsub.publisher"
    )
    error_message = "Each VM pulls its wake and publishes its report as its own account."
  }
  assert {
    condition = (
      google_pubsub_topic.release_reports["main"].name == "ge-dev-main-release-reports"
      && google_pubsub_topic.release_reports["zero"].name == "ge-dev-zero-release-reports"
      && google_pubsub_topic_iam_member.vm_reports_release["main"].topic == "ge-dev-main-release-reports"
      && google_pubsub_topic_iam_member.vm_reports_release["zero"].topic == "ge-dev-zero-release-reports"
      && google_pubsub_topic_iam_member.vm_reports_release["main"].member == "serviceAccount:ge-dev-runtime@test.iam.gserviceaccount.com"
    )
    error_message = "Each VM publishes only to its own report topic, so neither can send the other's report."
  }
  assert {
    condition = (
      google_pubsub_subscription.release_reports["main"].name == "ge-dev-main-release-reports"
      && google_pubsub_subscription.release_reports["zero"].name == "ge-dev-zero-release-reports"
    )
    error_message = "Deploy reads each VM's reports on the subscription its metadata names."
  }
  assert {
    condition = (
      toset(keys(google_pubsub_subscription_iam_member.release_reports_readers)) == toset(["main", "zero"])
      && google_pubsub_subscription_iam_member.release_reports_readers["zero"].member == "serviceAccount:ge-dev-deployer@test.iam.gserviceaccount.com"
      && google_pubsub_subscription_iam_member.release_reports_readers["zero"].subscription == "ge-dev-zero-release-reports"
      && google_pubsub_subscription_iam_member.release_reports_readers["main"].subscription == "ge-dev-main-release-reports"
      && google_pubsub_subscription_iam_member.release_reports_readers["main"].role == "roles/pubsub.subscriber"
    )
    error_message = "Deploy alone reads a VM's reports; no other waiter shares its subscription."
  }
}
