variable "aws_registry" {
  type = object({
    account_id      = string
    phase_role_arns = set(string)
    worker_members  = set(string)
  })
  default = null
  validation {
    condition = var.aws_registry == null ? true : (
      can(regex("^[0-9]{12}$", var.aws_registry.account_id)) &&
      length(var.aws_registry.phase_role_arns) == 2 &&
      alltrue([for arn in var.aws_registry.phase_role_arns : can(regex("^arn:aws:iam::${var.aws_registry.account_id}:role/ge-awsbatch-us-east-2-(agent|grader)$", arn))])
    )
    error_message = "AWS registry federation requires the account's two us-east-2 phase roles."
  }
}

resource "google_project_service" "registry_identity" {
  for_each           = var.aws_registry == null ? toset([]) : toset(["sts.googleapis.com", "iamcredentials.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}
resource "google_service_account" "registry_puller" {
  count        = var.aws_registry == null ? 0 : 1
  account_id   = "ge-registry-puller"
  display_name = "Read-only central registry puller"
}
resource "google_artifact_registry_repository_iam_member" "aws_puller" {
  count      = var.aws_registry == null ? 0 : 1
  location   = var.region
  repository = google_artifact_registry_repository.ge.repository_id
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.registry_puller[0].email}"
}
resource "google_iam_workload_identity_pool" "aws_registry" {
  count                     = var.aws_registry == null ? 0 : 1
  workload_identity_pool_id = "ge-aws-registry"
}
resource "google_iam_workload_identity_pool_provider" "aws_registry" {
  count                              = var.aws_registry == null ? 0 : 1
  workload_identity_pool_id          = google_iam_workload_identity_pool.aws_registry[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "aws-phases"
  aws { account_id = var.aws_registry.account_id }
  attribute_mapping = {
    "google.subject"     = "assertion.arn"
    "attribute.aws_role" = "assertion.arn.contains('assumed-role') ? assertion.arn.extract('{account_arn}assumed-role/') + 'assumed-role/' + assertion.arn.extract('assumed-role/{role_name}/') : assertion.arn"
  }
  attribute_condition = "attribute.aws_role in ${jsonencode([for arn in sort(tolist(var.aws_registry.phase_role_arns)) : replace(replace(arn, ":iam:", ":sts:"), ":role/", ":assumed-role/")])}"
  depends_on          = [google_project_service.registry_identity]
}
resource "google_service_account_iam_member" "aws_registry" {
  for_each           = var.aws_registry == null ? toset([]) : var.aws_registry.phase_role_arns
  service_account_id = google_service_account.registry_puller[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.aws_registry[0].name}/attribute.aws_role/${replace(replace(each.value, ":iam:", ":sts:"), ":role/", ":assumed-role/")}"
}
resource "google_service_account_iam_member" "registry_worker" {
  for_each           = var.aws_registry == null ? toset([]) : var.aws_registry.worker_members
  service_account_id = google_service_account.registry_puller[0].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}
output "aws_registry" {
  value = var.aws_registry == null ? null : {
    authorized_regions     = sort(distinct([for arn in var.aws_registry.phase_role_arns : regex("role/ge-awsbatch-(.*)-(agent|grader)$", arn)[0]]))
    repository             = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.ge.repository_id}"
    audience               = "//iam.googleapis.com/${google_iam_workload_identity_pool_provider.aws_registry[0].name}"
    puller_service_account = google_service_account.registry_puller[0].email
  }
}
