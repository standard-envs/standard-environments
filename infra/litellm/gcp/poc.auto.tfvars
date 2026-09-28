project_id       = "general-envs-poc-20260824"
region           = "us-east1"
environment_name = "poc"
# The main VM calls LiteLLM management as the GE runtime account (KTD1).
management_invoker_members = ["serviceAccount:ge-dev-runtime@general-envs-poc-20260824.iam.gserviceaccount.com"]
