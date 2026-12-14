project_id                   = "general-envs-poc-20260824"
region                       = "us-east1"
billing_export_table         = "general-envs-poc-20260824.billing_export.gcp_billing_export_resource_v1_01F136_DF2216_38A26E"
tier                         = "db-custom-2-13312"
disk_size_gb                 = 20
backup_start_time            = "07:00"
operator_impersonator_member = "user:davidbzyk@gmail.com"
database_collation           = "en_US.UTF8"
github_repository            = "standard-envs/standard-environments"
github_repository_id         = "1338716389"
github_repository_owner_id   = "368983307"
github_oidc_subject_prefix   = "repo:standard-envs@368983307/standard-environments@1338716389"
github_migration_environment = "database-migration-dev"
github_migration_approver_id = "130847618"
main_vm_enabled              = true
alert_email                  = "davidbzyk@gmail.com"
zero_enabled                 = true
zero_image                   = "us-east1-docker.pkg.dev/general-envs-poc-20260824/ge/zero@sha256:92aea27e06024513d61a7fe1f4fbe84bd640b10b95f03d59b7e807a079b22d2f"

# A name becomes ge-dev-<name>, whose ID rules the provider checks at plan; after apply,
# run grant_developer.sql as the migrator for each new row, which Terraform cannot do (developers.tf).
developers = {
  erickson   = "user:ericksontalaue@gmail.com"
  "david-m1" = "user:delraycapitalmanagement@gmail.com"
}
