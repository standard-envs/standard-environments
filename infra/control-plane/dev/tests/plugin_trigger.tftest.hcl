mock_provider "google" {}

override_resource {
  target = google_storage_bucket.cas
}

override_resource {
  target          = google_iam_workload_identity_pool.github_migrations
  override_during = plan
  values = {
    name = "projects/test/locations/global/workloadIdentityPools/ge-dev-github"
  }
}

override_resource {
  target          = google_service_account.plugin_run
  override_during = plan
  values = {
    email = "ge-dev-plugin-run@test.iam.gserviceaccount.com"
    name  = "projects/test/serviceAccounts/ge-dev-plugin-run@test.iam.gserviceaccount.com"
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

run "each_deployment_pulls_its_own_trigger_subscription_of_the_existing_topic" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      toset([for name, sub in google_pubsub_subscription.plugin_trigger : sub.name]) == toset(["alert-triage-gmail-prod", "alert-triage-gmail-staging"])
      && alltrue([
        for sub in google_pubsub_subscription.plugin_trigger :
        sub.topic == "projects/general-envs-poc-20260824/topics/alert-triage-gmail"
        && sub.message_retention_duration == "604800s"
        && sub.expiration_policy[0].ttl == ""
        && sub.ack_deadline_seconds == 120
      ])
    )
    error_message = "Each deployment gets a pull subscription on Gmail's topic, named <manifest subscription>-<deployment>, kept 7 days and never expiring."
  }

  assert {
    condition     = alltrue([for sub in google_pubsub_subscription.plugin_trigger : length(sub.push_config) == 0])
    error_message = "A trigger subscription stays pull: no push endpoint is configured."
  }
}

run "production_pulls_its_trigger_subscription_by_default" {
  command = plan

  assert {
    condition     = keys(google_pubsub_subscription.plugin_trigger) == ["alert-triage-gmail-prod"]
    error_message = "Production's deployment name is prod, so prod has a trigger subscription without a tfvars edit."
  }
}

run "the_worker_account_consumes_the_subscriptions_and_reads_only_the_intakes_secrets" {
  command = plan

  variables {
    event_deployments = ["prod", "staging"]
  }

  assert {
    condition = (
      length(google_pubsub_subscription_iam_member.worker_consumes_plugin_triggers) == 2
      && alltrue([
        for grant in google_pubsub_subscription_iam_member.worker_consumes_plugin_triggers :
        grant.role == "roles/pubsub.subscriber"
        && grant.member == "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"
      ])
    )
    error_message = "ge-batch-worker holds subscriber on every trigger subscription and nothing else there."
  }

  assert {
    condition = (
      toset([for grant in google_secret_manager_secret_iam_member.worker_reads_plugin_trigger_secrets : grant.secret_id]) == toset(["alert-triage-gmail-oauth-client", "alert-triage-gmail-refresh-token", "alert-triage-github-app", "alert-triage-slack-bot-token", "alert-triage-gmail-web-client", "alert-triage-github-oauth-client"])
      && alltrue([
        for grant in google_secret_manager_secret_iam_member.worker_reads_plugin_trigger_secrets :
        grant.role == "roles/secretmanager.secretAccessor"
        && grant.member == "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"
      ])
    )
    error_message = "ge-batch-worker reads exactly the Gmail, Web client, GitHub App, GitHub OAuth client and Slack secrets the intake names, once however many deployments there are."
  }
  assert {
    condition = (
      toset([for grant in google_secret_manager_secret_iam_member.worker_writes_plugin_sign_in_secrets : grant.secret_id]) == toset(["alert-triage-gmail-oauth-client", "alert-triage-gmail-refresh-token", "alert-triage-github-oauth-token"])
      && alltrue([
        for grant in google_secret_manager_secret_iam_member.worker_writes_plugin_sign_in_secrets :
        grant.role == "roles/secretmanager.secretVersionAdder"
        && grant.member == "serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"
      ])
    )
    error_message = "Only ge-batch-worker adds versions, only to the Gmail client, the refresh token and the GitHub sign-in token, and reads nothing through that grant."
  }
}
