mock_provider "aws" {}
mock_provider "google" {}

override_data {
  target = data.terraform_remote_state.control_plane
  values = {
    outputs = {
      runtime_service_account = "ge-dev-runtime@test.iam.gserviceaccount.com"
      main_vm_egress_ip       = "203.0.113.7"
    }
  }
}

override_data {
  target = data.google_service_account.worker
  values = { unique_id = "104729000000000000001" }
}

override_resource {
  target = aws_security_group.trial
  values = {
    id  = "sg-0123456789abcdef0"
    arn = "arn:aws:ec2:us-east-2:076463784618:security-group/sg-0123456789abcdef0"
  }
}

variables {
  account_id                 = "076463784618"
  region                     = "us-east-2"
  project_id                 = "test"
  control_plane_state_bucket = "test-tfstate"
}

run "ssh_is_open_only_to_the_worker_address" {
  command = apply

  assert {
    condition = (
      aws_vpc_security_group_ingress_rule.worker_ssh.cidr_ipv4 == "203.0.113.7/32"
      && aws_vpc_security_group_ingress_rule.worker_ssh.from_port == 22
      && aws_vpc_security_group_ingress_rule.worker_ssh.to_port == 22
      && aws_vpc_security_group_ingress_rule.worker_ssh.ip_protocol == "tcp"
      && aws_security_group.trial.vpc_id == aws_default_vpc.this.id
    )
    error_message = "The one ingress rule is TCP 22 from the worker's /32, in the default VPC (KTD14)."
  }

  assert {
    condition = (
      aws_ec2_instance_metadata_defaults.this.http_tokens == "required"
      && aws_ec2_instance_metadata_defaults.this.http_put_response_hop_limit == 1
    )
    error_message = "Trial VMs need IMDSv2 with one hop, so containers cannot reach metadata."
  }
}

run "the_worker_is_keyless_and_narrow" {
  command = apply

  assert {
    condition = jsondecode(aws_iam_role.worker.assume_role_policy).Statement[0].Condition.StringEquals == {
      "accounts.google.com:aud"  = "104729000000000000001"
      "accounts.google.com:oaud" = "104729000000000000001"
      "accounts.google.com:sub"  = "104729000000000000001"
    }
    error_message = "Only the main VM's service account, with a token minted for this role, assumes it (OQ4)."
  }

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s
      if s.Action == "ec2:TerminateInstances"
    ]).Condition == { StringEquals = { "aws:ResourceTag/ge:managed" = "ec2" } }
    error_message = "The worker terminates only instances tagged ge:managed=ec2."
  }

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s
      if s.Action == "ec2:RunInstances" && s.Resource == "arn:aws:ec2:us-east-2:076463784618:instance/*"
      ]).Condition == { StringEquals = {
      "aws:RequestTag/ge:managed" = "ec2"
      "ec2:InstanceType" = [
        "m7i-flex.large", "m7i-flex.xlarge", "m7i-flex.2xlarge", "m7i-flex.4xlarge", "m7i-flex.8xlarge",
      ]
    } }
    error_message = "An instance launches only tagged ge:managed=ec2 and at one of the lane's sizes."
  }

  assert {
    condition = one([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s
      if s.Action == "ec2:RunInstances" && s.Resource == "arn:aws:ec2:us-east-2:076463784618:volume/*"
    ]).Condition == { NumericLessThanEquals = { "ec2:VolumeSize" = 500 } }
    error_message = "A launch may attach no volume above the lane's disk cap."
  }

  assert {
    condition     = output.managed_tag == { key = "ge:managed", value = "ec2" }
    error_message = "The lane tag is exposed for the runtime, from ge_core/ec2_lane.json."
  }

  assert {
    condition = contains(one([
      for s in jsondecode(aws_iam_role_policy.worker.policy).Statement : s
      if s.Sid == "LaunchIntoTheTrialGroup"
    ]).Resource, aws_security_group.trial.arn)
    error_message = "Launches name the trial security group and no other."
  }

  assert {
    condition     = output.security_group_id == "sg-0123456789abcdef0" && output.web_identity_audience == "104729000000000000001"
    error_message = "The outputs feed Ec2Settings."
  }
}
