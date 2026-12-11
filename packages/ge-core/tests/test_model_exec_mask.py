"""The task exec mask blanks every model field pinned Harbor reads."""

from ge_core.benchmark_agents.exec_env import model_exec_mask
from ge_core.harbor.import_environment import local_litellm_model_cost_map

# Preload the Harbor module that defines the AWS and Vertex environment fields.
with local_litellm_model_cost_map():
    import harbor.llms.litellm_config  # noqa: F401


def test_the_mask_blanks_cloud_identities_harbor_reads_outside_its_provider_table():
    """Harbor 0.25 passes these to LiteLLM as arguments; its provider rows omit some."""
    env = {
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLEKEYID",
        "AWS_SECRET_ACCESS_KEY": "scoped-secret",
        "AWS_SESSION_TOKEN": "scoped-token",
        "AWS_REGION": "us-east-1",
        "VERTEXAI_PROJECT": "scoped-project",
        "VERTEXAI_LOCATION": "us-central1",
        "GOOGLE_APPLICATION_CREDENTIALS": "/run/scoped/credentials.json",
        "TASK_COPY_OF_KEY_ID": "AKIAEXAMPLEKEYID",
        "TASK_SETTING": "kept",
    }

    assert model_exec_mask(env) == {name: "" for name in env if name != "TASK_SETTING"}


def test_the_mask_blanks_the_url_name_harbor_falls_back_to():
    """Vertex's row names no URL variable, so Harbor reads VERTEX_AI_BASE_URL."""
    env = {"VERTEX_AI_BASE_URL": "https://scoped.example", "TASK_SETTING": "kept"}

    assert model_exec_mask(env) == {"VERTEX_AI_BASE_URL": ""}


def test_the_artifact_scrubber_names_every_aws_identity_variable_the_mask_blanks():
    """One list feeds both: a scoped AWS secret the mask blanks is scrubbed too."""
    from ge_core.benchmark_agents.artifacts import credential_env_names
    from ge_core.benchmark_agents.exec_env import aws_identity_key_names

    names = {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"}
    assert aws_identity_key_names() == names
    assert names <= credential_env_names()
    assert "AWS_BEARER_TOKEN_BEDROCK" in credential_env_names()
