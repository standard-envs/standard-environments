"""Task secrets: saved credentials a task may read by the env name it declares.

A second secret (GITHUB_TOKEN) is a row here beside its `CredentialProvider` member."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from ge_core.models.credential import CredentialKind, CredentialProvider

__all__ = [
    "TASK_SECRETS",
    "TASK_SECRET_ENV_NAMES",
    "TaskSecretProvider",
    "provider_for_env",
]


@dataclass(frozen=True)
class TaskSecretProvider:
    """One saved credential and the host variables a task reads it as."""

    credential_provider: CredentialProvider
    kinds: tuple[CredentialKind, ...]
    env_names: tuple[str, ...]


TASK_SECRETS: Mapping[str, TaskSecretProvider] = MappingProxyType(
    {
        "huggingface": TaskSecretProvider(
            credential_provider=CredentialProvider.HUGGINGFACE,
            kinds=(CredentialKind.API_KEY,),
            env_names=("HF_TOKEN",),
        ),
    }
)

TASK_SECRET_ENV_NAMES: frozenset[str] = frozenset(
    name for row in TASK_SECRETS.values() for name in row.env_names
)


def provider_for_env(name: str) -> TaskSecretProvider | None:
    """The registry row that fills host variable *name*, or None."""
    return next((row for row in TASK_SECRETS.values() if name in row.env_names), None)
