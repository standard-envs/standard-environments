"""The `.env` a run of a package's own `start.sh` finds: names, picks and file text."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, PlainSerializer, StringConstraints

from ge_cli_core.repo_manifest import LAUNCHER

__all__ = [
    "ENV_EXAMPLES",
    "DeclaredName",
    "LoginPart",
    "PlainValue",
    "SavedLogin",
    "StartEnv",
    "declared_names",
    "start_env_text",
]

#: Where a stored package can hold its `.env.example`: its task's, then its launcher's.
ENV_EXAMPLES = (
    ".env.example",
    f"{LAUNCHER}/task/.env.example",
    f"{LAUNCHER}/.env.example",
)

#: What of a saved login a name takes: its key or token, or a proxy's address.
LoginPart = Literal["key", "address"]

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_DECLARED = re.compile(
    rf"^[ \t]*(#[# \t]*)?(?:export[ \t]+)?({_NAME})[ \t]*=", re.MULTILINE
)


@dataclass(frozen=True)
class DeclaredName:
    """One name an `.env.example` declares; a commented line is optional."""

    name: str
    optional: bool


class SavedLogin(BaseModel):
    """A name filled from one of the submitter's saved credentials."""

    model_config = ConfigDict(extra="forbid")

    #: Text once dumped, as the job row's JSON config stores it.
    credential: Annotated[UUID, PlainSerializer(str)]
    part: LoginPart = "key"


class PlainValue(BaseModel):
    """A name filled with text stored with the run; an `.env` line holds no break."""

    model_config = ConfigDict(extra="forbid")

    value: Annotated[str, StringConstraints(pattern=r"\A[^\r\n]*\z")]


StartEnv = dict[
    Annotated[str, StringConstraints(pattern=rf"\A{_NAME}\z")], SavedLogin | PlainValue
]


def declared_names(example: str) -> tuple[DeclaredName, ...]:
    """The names *example* declares, live lines first, each once in file order."""
    lines = [(name, bool(comment)) for comment, name in _DECLARED.findall(example)]
    live = dict.fromkeys(name for name, commented in lines if not commented)
    rest = dict.fromkeys(name for name, commented in lines if commented)
    return (
        *(DeclaredName(name, optional=False) for name in live),
        *(DeclaredName(name, optional=True) for name in rest if name not in live),
    )


def start_env_text(env: Mapping[str, Any] | None, secrets: Mapping[str, str]) -> str:
    """The `.env` for a job's *env*: its plain values, and *secrets* for the names that
    picked a saved login, read alike by a launcher that sources it or parses it."""
    lines = []
    for name, entry in (env or {}).items():
        value = entry["value"] if "value" in entry else secrets.get(name)
        if value is None:
            continue
        # `shlex` splits a value at a single quote; a parser strips one pair alone.
        quoted = f'"{value}"' if "'" in value else shlex.quote(value)
        lines.append(f"{name}={quoted}\n")
    return "".join(lines)
