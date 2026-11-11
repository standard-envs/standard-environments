project_id       = "general-envs-poc-20260824"
region           = "us-east1"
environment_name = "poc"
# The address Settings shows beside a gateway key (needs a CNAME to ghs.googlehosted.com).
runtime_public_domain = "gateway.standardenvs.com"
# The main VM calls LiteLLM management as the GE runtime account (KTD1).
management_invoker_members = ["serviceAccount:ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com"]
# The principal's laptop calls LiteLLM management by impersonating the control client.
control_plane_impersonator_members = ["user:davidbzyk@gmail.com"]
# LiteLLM's hook asks the API here for a saved key on its first use.
api_base_url = "https://dev.standardenvs.com/api"
# The worker indexes call records from the bucket's notices (infra/gcpbatch's worker account).
call_record_subscriber_members = ["serviceAccount:ge-batch-worker@general-envs-poc-20260824.iam.gserviceaccount.com"]
