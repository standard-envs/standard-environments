"""Validated wire contract for one Harbor credential role."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

__all__ = ["RoleCredentialChannel"]


@dataclass(frozen=True)
class RoleCredentialChannel(Mapping[str, str]):
    """Values to apply and contributed keys to delete for exactly one role.

    Implementing ``Mapping`` keeps callers that inspect selected values simple;
    ``unset`` remains explicit and is never represented as an empty secret.
    """

    env: dict[str, str] = field(default_factory=dict)
    unset: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        env = dict(self.env)
        unset = frozenset(self.unset)
        if not all(isinstance(name, str) and name for name in env):
            raise ValueError("credential channel env names must be non-empty strings")
        if not all(isinstance(value, str) and value for value in env.values()):
            raise ValueError("credential channel env values must be non-empty strings")
        if not all(isinstance(name, str) and name for name in unset):
            raise ValueError("credential channel unset names must be non-empty strings")
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "unset", unset)

    def __getitem__(self, name: str) -> str:
        return self.env[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.env)

    def __len__(self) -> int:
        return len(self.env)

    def __bool__(self) -> bool:
        return bool(self.env or self.unset)

    def __repr__(self) -> str:
        env_names = ", ".join(sorted(self.env))
        unset_names = ", ".join(sorted(self.unset))
        return f"RoleCredentialChannel(env=[{env_names}], unset=[{unset_names}])"

    __str__ = __repr__

    def to_payload(self) -> dict[str, object]:
        return {"env": self.env, "unset": sorted(self.unset)}

    @classmethod
    def from_payload(cls, value: Any) -> RoleCredentialChannel:
        if not isinstance(value, dict) or set(value) != {"env", "unset"}:
            raise ValueError("credential channel must contain env and unset")
        env = value["env"]
        unset = value["unset"]
        if not isinstance(env, dict) or not all(
            isinstance(name, str) and isinstance(secret, str)
            for name, secret in env.items()
        ):
            raise ValueError("credential channel env is not a string mapping")
        if not isinstance(unset, list) or not all(
            isinstance(name, str) for name in unset
        ):
            raise ValueError("credential channel unset is not a string list")
        if len(set(unset)) != len(unset):
            raise ValueError("credential channel unset contains duplicates")
        return cls(env=env, unset=frozenset(unset))
