mock_provider "google" {}

override_resource {
  target          = google_pubsub_topic.bake_events
  override_during = plan
  values          = { id = "projects/ge-test/topics/ge-batch-bake-events" }
}

override_resource {
  target          = google_logging_project_sink.bake_events
  override_during = plan
  values          = { writer_identity = "serviceAccount:sink@ge-test.iam.gserviceaccount.com" }
}

run "only_bake_shutdowns_reach_the_operator_topic" {
  command = plan

  variables {
    project_id = "ge-test"
  }

  assert {
    condition = (
      google_pubsub_topic.bake_events.name == "ge-batch-bake-events"
      && google_logging_project_sink.bake_events.destination == "pubsub.googleapis.com/projects/ge-test/topics/ge-batch-bake-events"
      && google_logging_project_sink.bake_events.filter == join(" AND ", [
        "resource.type=\"gce_instance\"",
        "protoPayload.resourceName:\"/instances/ge-bake-\"",
        "((log_id(\"cloudaudit.googleapis.com/system_event\") AND protoPayload.methodName=\"compute.instances.guestTerminate\") OR (log_id(\"cloudaudit.googleapis.com/activity\") AND operation.last=true AND protoPayload.methodName=~\"^(v1|beta|alpha)[.]compute[.]instances[.]stop$\"))",
      ])
    )
    error_message = "Route guest shutdown and completed stop entries for bake VMs to the bake topic."
  }

  assert {
    condition = (
      google_logging_project_sink.bake_events.unique_writer_identity
      && google_pubsub_topic_iam_member.sink_publishes_bake_events.topic == "ge-batch-bake-events"
      && google_pubsub_topic_iam_member.sink_publishes_bake_events.role == "roles/pubsub.publisher"
      && google_pubsub_topic_iam_member.sink_publishes_bake_events.member == "serviceAccount:sink@ge-test.iam.gserviceaccount.com"
    )
    error_message = "The Logging sink's writer identity publishes shutdown events."
  }
}
