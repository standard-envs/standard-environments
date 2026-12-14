"""Validated wire contract for one Harbor credential role."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = [
    "SERVICE_CHANNEL_PATH_ENV",
    "RoleCredentialChannel",
    "agent_model_key",
    "read_role_credential_channel",
]

_MAX_CHANNEL_BYTES = 1024 * 1024
#: Names the owner-only file holding a run's service channel; the path is no secret.
SERVICE_CHANNEL_PATH_ENV = "GE_SERVICE_CHANNEL"


def agent_model_key(name: str, model: str) -> str:
    """Match an agent entry before and after Harbor adds the CLI protocol prefix."""
    return f"{name}/{model.rsplit('/', 1)[-1]}"


def _own_values(own: Any) -> bool:
    """Whether one agent's own values are `{"env": str->str, "kwargs": object}`."""
    if not isinstance(own, dict) or not set(own) <= {"env", "kwargs"}:
        return False
    env, kwargs = own.get("env", {}), own.get("kwargs", {})
    return (
        isinstance(env, dict)
        and isinstance(kwargs, dict)
        and all(isinstance(v, str) and v and k for k, v in env.items())
        and all(kwargs)
    )


@dataclass(frozen=True)
class RoleCredentialChannel(Mapping[str, str]):
    """Values to apply and contributed keys to delete for exactly one role.

    Implementing ``Mapping`` keeps callers that inspect selected values simple;
    ``unset`` remains explicit and is never represented as an empty secret.
    """

    env: dict[str, str] = field(default_factory=dict)
    unset: frozenset[str] = frozenset()
    #: Non-secret Harbor ``agents[].kwargs`` a delivery channel needs beside
    #: its variables (a gateway endpoint kwarg, a provider mode switch).
    kwargs: dict[str, Any] = field(default_factory=dict)
    #: Client settings by harness name and private grants by harness/model:
    #: `{"env": {...}, "kwargs": {...}}`, applied after the shared values.
    per_agent: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Keys the task declares as a no-default template that the role has no value
    #: for: set to the empty string, never given as an empty ``env`` value.
    blank: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        env = dict(self.env)
        unset = frozenset(self.unset)
        try:
            kwargs = json.loads(json.dumps(dict(self.kwargs)))
            per_agent = json.loads(json.dumps(dict(self.per_agent)))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(
                "credential channel kwargs and per-agent values must be JSON objects"
            ) from exc
        if not all(name and _own_values(own) for name, own in per_agent.items()):
            raise ValueError(
                "credential channel per-agent values must be env and kwargs by agent"
            )
        if not all(isinstance(name, str) and name for name in kwargs):
            raise ValueError("credential channel kwargs names must be non-empty")
        if not all(isinstance(name, str) and name for name in env):
            raise ValueError("credential channel env names must be non-empty strings")
        if not all(isinstance(value, str) and value for value in env.values()):
            raise ValueError("credential channel env values must be non-empty strings")
        if not all(isinstance(name, str) and name for name in unset):
            raise ValueError("credential channel unset names must be non-empty strings")
        blank = frozenset(self.blank)
        if not all(isinstance(name, str) and name for name in blank):
            raise ValueError("credential channel blank names must be non-empty strings")
        object.__setattr__(self, "blank", blank)
        object.__setattr__(self, "env", env)
        object.__setattr__(self, "unset", unset)
        object.__setattr__(self, "kwargs", kwargs)
        object.__setattr__(self, "per_agent", per_agent)

    def __getitem__(self, name: str) -> str:
        return self.env[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self.env)

    def __len__(self) -> int:
        return len(self.env)

    def __bool__(self) -> bool:
        return bool(
            self.env or self.unset or self.kwargs or self.per_agent or self.blank
        )

    def __repr__(self) -> str:
        env_names = ", ".join(sorted(self.env))
        unset_names = ", ".join(sorted(self.unset))
        kwargs_names = ", ".join(sorted(self.kwargs))
        agent_names = ", ".join(sorted(self.per_agent))
        blank_names = ", ".join(sorted(self.blank))
        return (
            f"RoleCredentialChannel(env=[{env_names}], unset=[{unset_names}], "
            f"kwargs=[{kwargs_names}], per_agent=[{agent_names}], "
            f"blank=[{blank_names}])"
        )

    __str__ = __repr__

    def to_payload(self) -> dict[str, object]:
        """The channel as its JSON payload, blank names included."""
        payload: dict[str, object] = {"env": self.env, "unset": sorted(self.unset)}
        if self.kwargs:
            payload["kwargs"] = self.kwargs
        if self.per_agent:
            payload["per_agent"] = self.per_agent
        if self.blank:
            payload["blank"] = sorted(self.blank)
        return payload

    @classmethod
    def from_payload(cls, value: Any) -> RoleCredentialChannel:
        """Rebuild a channel from its payload; an unknown key is refused."""
        if not isinstance(value, dict) or not (
            {"env", "unset"}
            <= set(value)
            <= {"env", "unset", "kwargs", "per_agent", "blank"}
        ):
            raise ValueError("credential channel must contain env and unset")
        env = value["env"]
        unset = value["unset"]
        kwargs = value.get("kwargs", {})
        if not isinstance(kwargs, dict):
            raise ValueError("credential channel kwargs is not an object")
        per_agent = value.get("per_agent", {})
        if not isinstance(per_agent, dict):
            raise ValueError("credential channel per-agent values is not an object")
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
        blank = value.get("blank", [])
        if not isinstance(blank, list) or not all(isinstance(n, str) for n in blank):
            raise ValueError("credential channel blank is not a string list")
        return cls(
            env=env,
            unset=frozenset(unset),
            kwargs=kwargs,
            per_agent=per_agent,
            blank=frozenset(blank),
        )


def read_role_credential_channel(
    path: Path, *, consume: bool = False
) -> RoleCredentialChannel:
    """Read a bounded owner-private role channel without following symlinks.

    Values are deliberately never included in diagnostics. ``consume`` is for
    one-shot staging files owned by the trusted launcher; callers passing a
    durable source file leave it intact and copy it into that staging boundary.
    """
    descriptor = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags)
        except OSError as exc:
            raise ValueError(
                "credential channel must be a readable regular file"
            ) from exc
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("credential channel must be a readable regular file")
        if metadata.st_uid != os.getuid():
            raise ValueError("credential channel must be owned by the current user")
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            raise ValueError("credential channel must have mode 0600")
        if metadata.st_size > _MAX_CHANNEL_BYTES:
            raise ValueError("credential channel is too large")
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = -1
            payload = stream.read(_MAX_CHANNEL_BYTES + 1)
        if len(payload) > _MAX_CHANNEL_BYTES:
            raise ValueError("credential channel is too large")
        try:
            value = json.loads(payload)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("credential channel is not valid JSON") from exc
        return RoleCredentialChannel.from_payload(value)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if consume:
            path.unlink(missing_ok=True)
