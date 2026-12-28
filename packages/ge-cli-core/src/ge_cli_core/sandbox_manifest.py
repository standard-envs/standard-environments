"""The independent [sandbox] section of a repository manifest."""

from __future__ import annotations

import re
import tomllib
from datetime import timedelta
from io import BytesIO
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from ge_cli_core.repo_manifest import MAX_MANIFEST_BYTES, relative_repo_path
from ge_cli_core.secret_scan import DEFAULT_KEY_PREFIX, platform_key, scan_file

_DISKS = {"micro": 50, "small": 50, "medium": 50, "large": 100, "xl": 100}
_REFERENCE = re.compile(r"(?<!\$)\{(\w+)\}")
_VARIABLES = {key: "SE_" + key.upper() for key in ("name", "repo", "branch", "prompt")}
_PLATFORM = platform_key(DEFAULT_KEY_PREFIX)
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_RepoPath = Annotated[str, AfterValidator(relative_repo_path)]
_RULES: dict[str, str] = {}


class SandboxInvalid(ValueError):
    """An invalid sandbox declaration, described without its input values."""


def duration(value: str) -> timedelta:
    """Read a positive duration in whole minutes or hours."""
    if not re.fullmatch(r"[1-9][0-9]*[mh]", value):
        raise SandboxInvalid("use a positive duration such as 90m or 24h")
    try:
        return timedelta(minutes=int(value[:-1]) * (60 if value.endswith("h") else 1))
    except (ValueError, OverflowError):
        raise SandboxInvalid("duration cannot be represented as a timedelta") from None


def _matching(pattern: str, rule: str) -> Any:
    """Constrain text to *pattern* and keep the words an error says for it."""
    _RULES[pattern] = rule
    return Field(pattern=pattern)


_Name = Annotated[
    str,
    _matching(
        r"^[a-z0-9][a-z0-9-]*$",
        "use lowercase ASCII letters, digits and hyphens, "
        "starting with a letter or digit",
    ),
]
_Repo = Annotated[
    str,
    _matching(
        r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$",
        "write owner/name with ASCII letters, digits, dots, "
        "underscores or hyphens in each part",
    ),
]
_Branch = Annotated[
    str,
    _matching(
        r"^[^\s-]\S*$",
        "use a nonempty name without whitespace that does not start with a hyphen",
    ),
]
_SecretName = Annotated[
    str,
    _matching(
        r"^[A-Za-z_][A-Za-z0-9_]*$",
        "use a nonempty name of ASCII letters, digits and underscores "
        "that does not start with a digit",
    ),
]
_McpName = Annotated[
    str,
    _matching(
        r"^[A-Za-z0-9_-]+$",
        "use a nonempty name of ASCII letters, digits, underscores and hyphens",
    ),
]
_Tailnet = Annotated[
    str, _matching(r"^[^\s=]+$", "use a nonempty name without whitespace or =")
]
_Host = Annotated[
    str, _matching(r"^[^\s/]+$", "use a nonempty host without whitespace or /")
]


class _Table(BaseModel):
    """Reject misspellings and implicit conversions throughout the sandbox."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SandboxStart(_Table):
    """Use bare placeholders. Passing expanded values to eval or shell arithmetic
    can still execute prompt text as code."""

    command: str = ""
    prompt: str = "{prompt}"

    @field_validator("command", "prompt")
    @classmethod
    def placeholders(cls, value: str, info: ValidationInfo) -> str:
        """Check names in both templates and shell quoting in the command."""
        quote = ""
        escaped = False
        start = 0
        for match in _REFERENCE.finditer(value):
            if match[1] not in _VARIABLES:
                raise ValueError("expected {name}, {repo}, {branch} or {prompt}")
            if info.field_name == "command":
                for char in value[start : match.start()]:
                    if escaped:
                        escaped = False
                    elif char == "\\" and quote != "'":
                        escaped = True
                    elif quote == char:
                        quote = ""
                    elif not quote and char in "'\"":
                        quote = char
                if quote or escaped:
                    raise ValueError("write command placeholders bare, without quotes")
                start = match.end()
        return value


class SandboxFinish(_Table):
    """How the sandbox finishes and what to save."""

    when: Literal["signal", "exit", "time"] = "signal"
    command: str = ""
    save: list[_RepoPath] = Field(default_factory=list)

    @field_validator("command")
    @classmethod
    def no_placeholders(cls, value: str) -> str:
        """Finish commands have no launch substitutions."""
        if _REFERENCE.search(value):
            raise ValueError("finish commands cannot contain placeholders")
        return value


class SandboxAccess(_Table):
    """Connections and network permissions requested by name."""

    secrets: list[_SecretName] = Field(default_factory=list)
    mcp: list[_McpName] = Field(default_factory=list)
    tailnet: _Tailnet | None = None
    network: Literal["open", "list", "off"] = "open"
    hosts: list[_Host] = Field(default_factory=list)


class SandboxSection(_Table):
    """A build and launch declaration independent of the eval manifest schema."""

    name: _Name
    dockerfile: _RepoPath = "Dockerfile"
    repo: _Repo | None = None
    branch: _Branch | None = None
    size: Literal["micro", "small", "medium", "large", "xl"]
    # Review #4452: Pydantic skips this factory when an earlier field fails.
    # validate_sandbox drops that skip error and keeps the field at fault.
    disk_gb: int = Field(default_factory=lambda data: _DISKS[data["size"]])
    stop_after: str = "1h"
    # A server stores the dump and reads it back refusing unknown keys, so an
    # unset value is left out of it for an older server to still read.
    on_timeout: Literal["stop", "delete"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Build-only registry credential name; omitted when unset for older servers.
    registry_secret: _SecretName | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    privileged: bool = True
    start: SandboxStart = Field(default_factory=SandboxStart)
    finish: SandboxFinish = Field(default_factory=SandboxFinish)
    access: SandboxAccess = Field(default_factory=SandboxAccess)

    @field_validator("repo")
    @classmethod
    def repository(cls, value: str | None) -> str | None:
        """Neither half of the repository name can be a dot segment."""
        if value and {".", ".."}.intersection(value.split("/")):
            raise ValueError("use owner/name without dot segments")
        return value

    @field_validator("disk_gb")
    @classmethod
    def enough_disk(cls, value: int, info: ValidationInfo) -> int:
        """Check an explicit disk against the machine size."""
        if "size" in info.data and value < _DISKS[info.data["size"]]:
            raise ValueError("disk is smaller than the machine's default")
        return value

    @field_validator("stop_after")
    @classmethod
    def expiry(cls, value: str) -> str:
        """Keep the original spelling after checking the duration."""
        duration(value)
        return value


def _credential(value: str) -> bool:
    """Use the upload scanner's content rules without its filename rules."""
    raw = value.encode()
    findings: list[str] = []
    scan_file(BytesIO(raw), "value", len(raw), 0, _PLATFORM, findings)
    return bool(findings)


def _check_text(value: object, field: str) -> None:
    """Check decoded strings under known fields, including list elements."""
    if isinstance(value, dict):
        for key, item in value.items():
            _check_text(item, f"{field}.{key}")
    elif isinstance(value, list):
        for item in value:
            _check_text(item, field)
    elif isinstance(value, str):
        if _INVALID_TEXT.search(value):
            raise SandboxInvalid(f"{field}: use valid Unicode text without NUL")
        if _credential(value):
            raise SandboxInvalid(f"{field}: looks like a credential")


def read_sandbox(raw: bytes) -> SandboxSection | None:
    """Read a sandbox table, ignoring unrelated declarations."""
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SandboxInvalid(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes")
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise SandboxInvalid("expected valid UTF-8 TOML") from None
    if "sandbox" not in document:
        return None
    return validate_sandbox(document["sandbox"])


def validate_sandbox(table: object) -> SandboxSection:
    """Validate the decoded sandbox table from a manifest or a page edit."""
    try:
        section = SandboxSection.model_validate(table)
    except ValidationError as exc:
        problems = []
        for error in exc.errors(include_input=False, include_url=False):
            # Pydantic reports the skipped disk_gb default beside the real fault.
            if error["type"] == "default_factory_not_called":
                continue
            path = ["sandbox"]
            for part in error["loc"]:
                if isinstance(part, str) and (
                    _INVALID_TEXT.search(part) or _credential(part)
                ):
                    break
                path.append(str(part))
            context = error.get("ctx", {})
            if error["type"] == "value_error":
                # A validator's own words, without pydantic's "Value error" label.
                message = str(context["error"])
            else:
                message = _RULES.get(context.get("pattern", ""), error["msg"])
            problems.append(f"{'.'.join(path)}: {message}")
        raise SandboxInvalid("; ".join(problems)) from None
    _check_text(section.model_dump(), "sandbox")
    return section


def render_start(
    section: SandboxSection,
    name: str,
    repo: str | None,
    branch: str | None,
    prompt: str,
) -> tuple[str, dict[str, str]]:
    """Substitute once, sending launch values only through the environment."""
    values = {
        "name": name,
        "repo": repo or "",
        "branch": branch or "",
        "prompt": prompt,
    }
    command = _REFERENCE.sub(lambda m: f'"${_VARIABLES[m[1]]}"', section.start.command)
    env = {_VARIABLES[k]: v for k, v in values.items() if k != "prompt"}
    # Review #4452: {prompt}, $SE_PROMPT and ${SE_PROMPT} opt in by text, even
    # in comments or quoted or escaped references. ${SE_PROMPT:-x} alone doesn't.
    # We pass the value through the environment. An author who writes eval
    # explicitly asks the sandbox shell to parse that value again as code.
    if re.search(r"\$(?:SE_PROMPT\b|\{SE_PROMPT\})", command):
        env["SE_PROMPT"] = _REFERENCE.sub(lambda m: values[m[1]], section.start.prompt)
    return command, env
