"""Keep host model configuration out of direct agents' task commands."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from harbor.agents.agent_auth_resolution import PROVIDERS, ModelConnectionSpec
from harbor.environments.base import BaseEnvironment
from harbor.utils.env import is_sensitive_env_key


def aws_identity_key_names() -> frozenset[str]:
    """The env names Harbor reads a scoped AWS identity's key, secret and token from."""
    # Imported here: this Harbor module loads LiteLLM, which the roster must not.
    from harbor.llms.litellm_config import _AWS_IDENTITY_PARAMETERS

    return frozenset(_AWS_IDENTITY_PARAMETERS.values())


def model_exec_mask(
    extra_env: Mapping[str, str],
    *,
    connection_spec: ModelConnectionSpec | None = None,
) -> dict[str, str]:
    """Blank configured model fields and copies of their nonempty secrets."""
    # Imported here: this Harbor module loads LiteLLM, which the roster must not.
    from harbor.llms.litellm_config import _AWS_PARAMETERS, _VERTEX_PARAMETERS

    native = (connection_spec or ModelConnectionSpec()).agent_provider_access
    # Harbor 0.25 reads cloud identities as LiteLLM arguments, outside its provider
    # table: a scoped SigV4 key pair is a secret, and Vertex's location is a field.
    key_names = {*native.api_key_candidate_names, *aws_identity_key_names()}
    reserved = key_names | set(native.base_url_candidate_names) | {"LITELLM_KEY"}
    reserved.update(name for names in _AWS_PARAMETERS.values() for name in names)
    reserved.update(_VERTEX_PARAMETERS.values())
    for provider, access in PROVIDERS.items():
        key_names.update(access.api_key_candidate_names)
        reserved.update(access.api_key_candidate_names)
        # A row that names no URL variable is read as <PROVIDER>_BASE_URL by Harbor.
        reserved.update(
            access.base_url_candidate_names
            or (f"{provider.upper().replace('-', '_')}_BASE_URL",)
        )
        reserved.update(access.extra_env_names)
    selected = reserved.intersection(extra_env)
    secret_values = {
        extra_env[name]
        for name in selected
        if extra_env[name] and (name in key_names or is_sensitive_env_key(name))
    }
    return {
        name: ""
        for name, value in extra_env.items()
        if name in selected or value in secret_values
    }


@contextmanager
def task_exec_scope(
    environment: BaseEnvironment,
    extra_env: Mapping[str, str],
    *,
    connection_spec: ModelConnectionSpec | None = None,
) -> Iterator[None]:
    """Mask model inputs for the entire task-operation and cleanup lifetime."""
    with environment.scoped_exec_env(
        model_exec_mask(extra_env, connection_spec=connection_spec)
    ):
        yield
