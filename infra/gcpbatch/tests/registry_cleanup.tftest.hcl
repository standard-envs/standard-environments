mock_provider "google" {}

# U10 (2026-10-02): batch-runner builds stop billing while idle; task images and the
# digest-pinned catalog-sync builds in the same repository are never matched.
run "runner_builds_have_a_cleanup_policy_scoped_to_their_packages" {
  command = plan

  assert {
    condition     = google_artifact_registry_repository.ge.cleanup_policy_dry_run == false
    error_message = "The cleanup policy acts; a dry run would leave every build billing."
  }

  assert {
    condition = alltrue([
      for policy in google_artifact_registry_repository.ge.cleanup_policies :
      alltrue(concat(
        [for c in policy.condition : toset(c.package_name_prefixes) == toset(["batch-runner"])],
        [for m in policy.most_recent_versions : toset(m.package_name_prefixes) == toset(["batch-runner"])],
      ))
    ])
    error_message = "Every rule names only batch-runner, never a task image or a digest-pinned package."
  }

  assert {
    condition = length([
      for policy in google_artifact_registry_repository.ge.cleanup_policies : policy
      if policy.action == "DELETE" && one(policy.condition).older_than == "2592000s"
    ]) == 1
    error_message = "One DELETE rule removes builds older than 30 days."
  }

  assert {
    condition = length([
      for policy in google_artifact_registry_repository.ge.cleanup_policies : policy
      if policy.action == "KEEP" && length(policy.most_recent_versions) == 1
      && one(policy.most_recent_versions).keep_count == 10
    ]) == 1
    error_message = "The ten newest builds of each package are kept whatever their age."
  }

  assert {
    condition = length([
      for policy in google_artifact_registry_repository.ge.cleanup_policies : policy
      if policy.action == "KEEP" && length(policy.condition) == 1
      && one(policy.condition).tag_state == "TAGGED"
      && toset(one(policy.condition).tag_prefixes) == toset(["main", "toolchain-"])
    ]) == 1
    error_message = "A build the worker resolves by tag (main, toolchain-*) is never deleted."
  }
}
