"""Keep host model configuration out of direct agents' task commands."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from harbor.agents.model_connection import PROVIDERS, ModelConnectionSpec
from harbor.environments.base import BaseEnvironment
from harbor.utils.env import is_sensitive_env_key


def model_exec_mask(
    extra_env: Mapping[str, str],
    *,
    connection_spec: ModelConnectionSpec | None = None,
) -> dict[str, str]:
    """Blank configured model fields and copies of their nonempty secrets."""
    spec = connection_spec or ModelConnectionSpec()
    key_names = set(spec.api_key_envs)
    reserved = key_names | set(spec.base_url_envs) | {"LITELLM_KEY"}
    for provider, access in PROVIDERS.items():
        key_names.update(access.api_key_envs)
        reserved.update(access.api_key_envs)
        reserved.update(
            access.base_url_envs or (f"{provider.upper().replace('-', '_')}_BASE_URL",)
        )
        reserved.update(access.extra_envs)
        reserved.update(name for name, _ in access.litellm_env_kwargs)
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
