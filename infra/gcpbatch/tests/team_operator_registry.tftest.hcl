mock_provider "google" {}

# ADR-0080: the team operator image has a repository of its own, which the trial VM reads
# and the operator pushes to. The private build takes the output as `--registry`.
run "the_team_operator_image_has_its_own_repository_and_two_grants" {
  command = plan

  override_resource {
    target          = google_service_account.runner
    override_during = plan
    values = {
      email = "runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/runner@test-project.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      google_artifact_registry_repository.team_operator.repository_id == "ge-team-operator"
      && google_artifact_registry_repository.team_operator.format == "DOCKER"
    )
    error_message = "The operator image has its own Docker repository, ge-team-operator."
  }

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.team_operator_pull.repository == "ge-team-operator"
      && google_artifact_registry_repository_iam_member.team_operator_pull.role == "roles/artifactregistry.reader"
      && google_artifact_registry_repository_iam_member.team_operator_pull.member == "serviceAccount:runner@test-project.iam.gserviceaccount.com"
    )
    error_message = "The trial VM's account holds reader on the operator repository itself."
  }

  assert {
    condition = (
      google_artifact_registry_repository_iam_member.team_operator_push.repository == "ge-team-operator"
      && google_artifact_registry_repository_iam_member.team_operator_push.role == "roles/artifactregistry.writer"
      && google_artifact_registry_repository_iam_member.team_operator_push.member == "user:operator@example.com"
    )
    error_message = "The operator's IAM member holds writer on the operator repository itself."
  }

  assert {
    condition     = endswith(output.team_operator_registry, "-docker.pkg.dev/${var.project_id}/ge-team-operator")
    error_message = "The output is the operator repository's path, which the private build takes as --registry."
  }
}
