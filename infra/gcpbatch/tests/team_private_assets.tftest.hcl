mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123" }
  }
  mock_data "google_storage_bucket" {
    defaults = {
      project_number              = 123
      uniform_bucket_level_access = true
    }
  }
}

# Opt-in private team asset reads: empty by default, one job account only, exact
# object or trailing-slash prefix, and contract metadata validated before any grant.
run "default_private_assets_add_no_role_or_grant" {
  command = plan

  variables {
    job_identity_canaries = []
  }

  assert {
    condition = (
      length(data.google_storage_bucket.team_private_asset) == 0 &&
      length(google_project_iam_custom_role.team_private_asset_reader) == 0 &&
      length(google_storage_bucket_iam_member.team_private_asset_read) == 0
    )
    error_message = "Unset private asset grants must add no custom role and no bucket IAM member."
  }
}

run "retains_the_unbound_private_asset_reader_role_between_grants" {
  command = plan

  variables {
    job_identity_canaries                 = []
    team_private_asset_grants             = {}
    retain_team_private_asset_reader_role = true
  }

  override_resource {
    target          = google_project_iam_custom_role.team_private_asset_reader[0]
    override_during = plan
    values          = { id = "projects/test-project/roles/geTeamPrivateAssetReader" }
  }

  assert {
    condition = (
      length(google_project_iam_custom_role.team_private_asset_reader) == 1 &&
      length(google_storage_bucket_iam_member.team_private_asset_read) == 0
    )
    error_message = "Role retention reserves the role ID without granting any private asset."
  }
}

run "canaries_without_private_assets_keep_their_existing_grants" {
  command = plan

  variables {
    job_identity_canaries     = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {}
  }

  override_resource {
    target          = google_service_account.canary_runner["11111111-1111-4111-8111-111111111111"]
    override_during = plan
    values = {
      email = "first-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/first-runner@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_project_iam_custom_role.canary_job_objects[0]
    override_during = plan
    values          = { id = "projects/test-project/roles/geBatchJobObjects" }
  }

  assert {
    condition = (
      length(google_project_iam_custom_role.team_private_asset_reader) == 0 &&
      length(google_storage_bucket_iam_member.team_private_asset_read) == 0 &&
      length(google_service_account.canary_runner) == 1 &&
      length(google_storage_managed_folder.canary_job) == 1 &&
      length(google_storage_managed_folder_iam_member.canary_job_objects) == 1 &&
      google_storage_managed_folder_iam_member.canary_job_objects["11111111-1111-4111-8111-111111111111"].bucket == "${var.project_id}-batch" &&
      google_storage_managed_folder_iam_member.canary_job_objects["11111111-1111-4111-8111-111111111111"].managed_folder == "jobs/11111111-1111-4111-8111-111111111111/" &&
      google_storage_managed_folder_iam_member.canary_job_objects["11111111-1111-4111-8111-111111111111"].role == "projects/test-project/roles/geBatchJobObjects" &&
      google_storage_managed_folder_iam_member.canary_job_objects["11111111-1111-4111-8111-111111111111"].member == "serviceAccount:first-runner@test-project.iam.gserviceaccount.com" &&
      length(google_storage_managed_folder_iam_member.canary_job_objects["11111111-1111-4111-8111-111111111111"].condition) == 0
    )
    error_message = "The canary runner must keep its unconditional job role on its own folder when no private asset is declared."
  }
}

run "one_job_reads_only_its_own_declared_private_asset" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries = [
      "11111111-1111-4111-8111-111111111111",
      "22222222-2222-4222-8222-222222222222",
    ]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
      team-beta = {
        job_id        = "22222222-2222-4222-8222-222222222222"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-beta/"
      }
    }
  }

  override_resource {
    target          = google_service_account.worker
    override_during = plan
    values = {
      email = "ge-batch-worker@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/ge-batch-worker@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_project_iam_custom_role.team_private_asset_reader[0]
    override_during = plan
    values          = { id = "projects/test-project/roles/geTeamPrivateAssetReader" }
  }

  override_resource {
    target          = google_service_account.canary_runner["11111111-1111-4111-8111-111111111111"]
    override_during = plan
    values = {
      email = "first-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/first-runner@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_service_account.canary_runner["22222222-2222-4222-8222-222222222222"]
    override_during = plan
    values = {
      email = "second-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/second-runner@test-project.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      google_project_iam_custom_role.team_private_asset_reader[0].role_id == "geTeamPrivateAssetReader" &&
      google_project_iam_custom_role.team_private_asset_reader[0].permissions == toset(["storage.objects.get"]) &&
      length(google_storage_bucket_iam_member.team_private_asset_read) == 2
    )
    error_message = "Private asset reads use a read-only get role and one bucket member per declared asset."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].bucket == "synthetic-team-assets" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].role == "projects/test-project/roles/geTeamPrivateAssetReader" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].member == "serviceAccount:first-runner@test-project.iam.gserviceaccount.com" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].condition[0].title == "team-private-asset-team-alpha" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].condition[0].expression == "resource.name == \"projects/_/buckets/synthetic-team-assets/objects/releases/team-alpha/manifest.json\"" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].condition[0].description == "job 11111111-1111-4111-8111-111111111111 exact object" &&
      !strcontains(google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].condition[0].description, "4100000000000001")
    )
    error_message = "The assigned job reads only the exact declared object; the IAM grant is name-only and does not embed generation or checksum."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].bucket == "synthetic-team-assets" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].role == "projects/test-project/roles/geTeamPrivateAssetReader" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].member == "serviceAccount:second-runner@test-project.iam.gserviceaccount.com" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].condition[0].title == "team-private-asset-team-beta" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].condition[0].expression == "resource.name.startsWith(\"projects/_/buckets/synthetic-team-assets/objects/releases/team-beta/\")" &&
      google_storage_bucket_iam_member.team_private_asset_read["team-beta"].condition[0].description == "job 22222222-2222-4222-8222-222222222222 prefix"
    )
    error_message = "A trailing-slash prefix uses startsWith only under that prefix, and each grant names only its own job account."
  }

  assert {
    condition = (
      google_storage_bucket_iam_member.team_private_asset_read["team-alpha"].member != google_storage_bucket_iam_member.team_private_asset_read["team-beta"].member
    )
    error_message = "Each private asset grant names only its own job account."
  }
}

run "unassigned_job_gets_no_private_asset_grant" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries = [
      "11111111-1111-4111-8111-111111111111",
      "22222222-2222-4222-8222-222222222222",
    ]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  override_resource {
    target          = google_service_account.worker
    override_during = plan
    values = {
      email = "ge-batch-worker@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/ge-batch-worker@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_project_iam_custom_role.team_private_asset_reader[0]
    override_during = plan
    values          = { id = "projects/test-project/roles/geTeamPrivateAssetReader" }
  }

  override_resource {
    target          = google_service_account.canary_runner["11111111-1111-4111-8111-111111111111"]
    override_during = plan
    values = {
      email = "first-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/first-runner@test-project.iam.gserviceaccount.com"
    }
  }

  override_resource {
    target          = google_service_account.canary_runner["22222222-2222-4222-8222-222222222222"]
    override_during = plan
    values = {
      email = "second-runner@test-project.iam.gserviceaccount.com"
      name  = "projects/test-project/serviceAccounts/second-runner@test-project.iam.gserviceaccount.com"
    }
  }

  assert {
    condition = (
      length(google_storage_bucket_iam_member.team_private_asset_read) == 1 &&
      alltrue([
        for grant in google_storage_bucket_iam_member.team_private_asset_read :
        grant.member == "serviceAccount:first-runner@test-project.iam.gserviceaccount.com"
      ])
    )
    error_message = "An unrelated job account receives no grant to another job's private asset."
  }
}

run "private_asset_requires_generation" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_invalid_generation" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "0"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_requires_checksum" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_invalid_checksum" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:not-a-sha256-digest"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_empty_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = ""
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_wildcard_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/*.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_parent_reference_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/../secret.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_leading_slash_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "/releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_cel_special_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/{team-alpha}/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_requires_assigned_canary_job" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["22222222-2222-4222-8222-222222222222"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_invalid_asset_key" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      "Team Alpha" = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_empty_path_segment" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases//team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_dot_path_segment" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/./team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_invalid_generation_on_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/"
        generation    = "not-a-generation"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_invalid_checksum_on_prefix" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/"
        checksum      = "sha256:short"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_overlong_asset_key" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_overlong_generation" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "99999999999999999999"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_accepts_maximum_generation" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "9223372036854775807"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
      team-beta = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-beta/"
        generation    = "9223372036854775807"
      }
    }
  }

  assert {
    condition     = length(google_storage_bucket_iam_member.team_private_asset_read) == 2
    error_message = "The largest GCS generation must be valid on exact objects and prefixes."
  }
}

run "private_asset_rejects_generation_above_int64" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "9223372036854775808"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_prefix_generation_above_int64" {
  command = plan

  variables {
    team_private_asset_buckets = ["synthetic-team-assets"]
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/"
        generation    = "9223372036854775808"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_unlisted_bucket" {
  command = plan

  variables {
    project_id                 = "test-project"
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_buckets = ["synthetic-allowed-bucket"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-team-assets"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  expect_failures = [var.team_private_asset_grants]
}

run "private_asset_rejects_batch_bucket" {
  command = plan

  variables {
    project_id                 = "test-project"
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_buckets = ["test-project-batch"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "test-project-batch"
        object_prefix = "jobs/"
      }
    }
  }

  expect_failures = [google_storage_bucket_iam_member.team_private_asset_read]
}

run "private_asset_rejects_cas_bucket" {
  command = plan

  variables {
    project_id                 = "test-project"
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_buckets = ["test-project-cas"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "test-project-cas"
        object_prefix = "sha256/"
      }
    }
  }

  expect_failures = [google_storage_bucket_iam_member.team_private_asset_read]
}

run "private_asset_rejects_invalid_bucket_name" {
  command = plan

  variables {
    team_private_asset_buckets = ["ab..cd"]
  }

  expect_failures = [var.team_private_asset_buckets]
}

run "private_asset_rejects_bucket_owned_by_another_project" {
  command = plan

  variables {
    project_id                 = "test-project"
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_buckets = ["synthetic-other-project-bucket"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-other-project-bucket"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  override_data {
    target = data.google_storage_bucket.team_private_asset["synthetic-other-project-bucket"]
    values = {
      project_number              = 999
      uniform_bucket_level_access = true
    }
  }

  expect_failures = [google_storage_bucket_iam_member.team_private_asset_read]
}

run "private_asset_rejects_bucket_without_uniform_access" {
  command = plan

  variables {
    project_id                 = "test-project"
    job_identity_canaries      = ["11111111-1111-4111-8111-111111111111"]
    team_private_asset_buckets = ["synthetic-fine-grained-bucket"]
    team_private_asset_grants = {
      team-alpha = {
        job_id        = "11111111-1111-4111-8111-111111111111"
        bucket        = "synthetic-fine-grained-bucket"
        object_prefix = "releases/team-alpha/manifest.json"
        generation    = "4100000000000001"
        checksum      = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      }
    }
  }

  override_data {
    target = data.google_storage_bucket.team_private_asset["synthetic-fine-grained-bucket"]
    values = {
      project_number              = 123
      uniform_bucket_level_access = false
    }
  }

  expect_failures = [google_storage_bucket_iam_member.team_private_asset_read]
}
