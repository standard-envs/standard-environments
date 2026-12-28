"""The `.env` a run of a package's own `start.sh` finds: names, picks and file text."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

import tomlkit
from pydantic import BaseModel, ConfigDict, PlainSerializer, StringConstraints

from ge_cli_core.repo_manifest import LAUNCHER
from ge_cli_core.scrubber import has_credential_shape, without_stray_whitespace

__all__ = [
    "ENV_EXAMPLES",
    "JUDGE_ENV_PREFIX",
    "TEAM_PROXY_NAMES",
    "DeclaredName",
    "LoginPart",
    "PlainValue",
    "SavedLogin",
    "StartEnv",
    "declared_names",
    "env_quoted",
    "judge_address_host",
    "login_texts",
    "launcher_gateway_env_names",
    "seat_login_names",
    "start_env_text",
    "with_verifier_host",
]

#: Where a stored package can hold its `.env.example`: its task's, then its launcher's.
ENV_EXAMPLES = (
    ".env.example",
    f"{LAUNCHER}/task/.env.example",
    f"{LAUNCHER}/.env.example",
)

#: What starts each name the package's judge reads its login from.
JUDGE_ENV_PREFIX = "JUDGE_ENV_"

#: Where a package reads the one CLI proxy its whole team uses: its address and its key.
#: The launch fills them, so no form asks for a name that starts with the first.
TEAM_PROXY_NAMES = ("LANE_PROXY", "LANE_PROXY_KEY")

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
    """A name filled with text stored with the run: an `.env` line holds no break, and
    the job row no NUL."""

    model_config = ConfigDict(extra="forbid")

    value: Annotated[str, StringConstraints(pattern=r"\A[^\x00\r\n]*\z")]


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


def seat_login_names(seat: str) -> tuple[str, str, str]:
    """Return the launcher names for a seat's address, key and auth mode."""
    prefix = "TEAM_SEAT_" + re.sub("[^A-Z0-9]", "_", seat.upper())
    return f"{prefix}_URL", f"{prefix}_KEY", f"{prefix}_AUTH"


def launcher_gateway_env_names(launch: Mapping[str, Any]) -> set[str]:
    """The private variable names a launch's frozen gateway seats receive."""
    return {
        name
        for seat in launch.get("gateway_seats", {})
        for name in seat_login_names(seat)
    }


def env_quoted(value: str) -> str:
    """*value* in one pair of quotes, or none, as a shell reads it back unchanged."""
    if "'" not in value:
        return shlex.quote(value)
    # `shlex` splits at a single quote, which a parser that strips one pair cannot join.
    # It keeps these backslashes too: where no form suits both readers, sourcing wins.
    return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'


def login_texts(secret: str) -> list[str]:
    """What else a log can show of the login *secret*, for every masker: its text as a
    start.sh run gets it, cleaned, and as that run's `.env` escapes it for a shell."""
    cleaned = without_stray_whitespace(secret)
    held = env_quoted(cleaned)
    escaped = cleaned if cleaned in held else held[1:-1]
    # Review finding (a login too short once cleaned is never masked) shown invalid: a
    # save cleans it (`CredentialSecret`) and then refuses it as too short, API key and
    # API proxy alike, so only one saved before 2026-11-08 could be.
    return [
        text
        for text in dict.fromkeys((cleaned, escaped))
        if text != secret and has_credential_shape(text)
    ]


def judge_address_host(
    env: Mapping[str, Any] | None, secrets: Mapping[str, str]
) -> str | None:
    """The host a job's *env* sends the package's judge to, when its login has one."""
    for name, entry in (env or {}).items():
        if name.startswith(JUDGE_ENV_PREFIX) and entry.get("part") == "address":
            return urlsplit(secrets.get(name, "")).hostname
    return None


def with_verifier_host(task_toml: bytes, host: str) -> bytes:
    """*task_toml* with *host* on each allowlist only a verifier uses, as an ordinary
    run gives Harbor its judge's; unchanged when Harbor would refuse the name."""
    from harbor.models.task.config import normalize_allowed_hosts

    try:
        normalize_allowed_hosts([host])
    except ValueError:
        return task_toml
    document: Any = tomlkit.parse(task_toml)
    for scope in (document, *document.get("steps", [])):
        verifier = scope.get("verifier", {})
        for table in (verifier, verifier.get("environment", {})):
            if table.get("network_mode") != "allowlist":
                continue
            if "allowed_hosts" not in table:
                table["allowed_hosts"] = []
            if host not in table["allowed_hosts"]:
                table["allowed_hosts"].append(host)
    return tomlkit.dumps(document).encode()


def start_env_text(env: Mapping[str, Any] | None, secrets: Mapping[str, str]) -> str:
    """The `.env` for a job's *env*: its plain values, and *secrets* for the names that
    picked a saved login. A launcher that sources it reads each value exactly."""
    lines = []
    for name, entry in (env or {}).items():
        value = entry["value"] if "value" in entry else secrets.get(name)
        if value is None:
            continue
        # Review finding (the line needs `export`) shown invalid: `.env` holds
        # NAME=value lines, as `.env.example` does, and a parser that splits at `=`
        # takes `export` into the name. The package's launcher decides what it exports.
        lines.append(f"{name}={env_quoted(value)}\n")
    return "".join(lines)
