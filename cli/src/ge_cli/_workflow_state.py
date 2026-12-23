"""Persist workflow session state and project-specific settings."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

from ge_cli import COMMAND_NAMES
from ge_cli_core.harbor.safe_read import (
    linked_path,
    open_confined_bytes,
    read_confined_text,
    resolve_chosen_root,
)

if TYPE_CHECKING:
    from ge_cli._workflow_cli import WorkflowCli
    from ge_cli_core.claude_code_projection import TracingPeriods


class WorkflowConfigLink(ValueError):
    """A project workflow configuration path contains a symlink."""


class WorkflowUnsupportedPlatform(ValueError):
    """The platform cannot open workflow configuration safely."""


def require_supported() -> None:
    """Refuse workflow operations when directory-relative opens are unavailable."""
    if os.open not in os.supports_dir_fd:
        raise WorkflowUnsupportedPlatform(
            "workflow tracing is not supported on Windows yet"
        )


def config_homes() -> list[Path]:
    """The folders a login is read from, newest name first: only the first
    `<NAME>_CONFIG_HOME` that is set, else `~/.config/<name>` for each name."""
    for name in COMMAND_NAMES:
        # Review note (PR 1455): a set home is read alone, with no fallback to
        # `~/.config/ge`. Tests and CI set it to keep the real login out of reach,
        # and before this PR no `SE_CONFIG_HOME` existed, so no stored login is lost.
        if folder := os.environ.get(f"{name.upper()}_CONFIG_HOME"):
            return [Path(folder)]
    return [Path.home() / ".config" / name for name in COMMAND_NAMES]


def home() -> Path:
    """Return the user's workflow data folder."""
    return config_homes()[0] / "workflows"


def project_root(cwd: Path) -> Path:
    """Find the Git root, or use the current directory outside Git."""
    cwd = cwd.resolve()
    return next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)


def project_config(cwd: Path) -> Path:
    """Find the closest workflow file without crossing the project's Git root."""
    cwd = cwd.resolve()
    root = project_root(cwd)
    for directory in (cwd, *cwd.parents):
        candidate = directory / ".se" / "workflow.json"
        for relative in (".se", ".se/workflow.json"):
            if linked_path(directory, relative):
                raise WorkflowConfigLink(f"{directory / relative} is a symlink")
        if candidate.is_file():
            return candidate
        if directory == root:
            break
    return root / ".se" / "workflow.json"


def project_for(config: Path) -> Path:
    """Return the absolute project directory containing a workflow file."""
    return config.parent.parent.resolve()


@dataclass(frozen=True)
class Settings:
    """A CLI's private file and the switch boundary from the same open descriptor."""

    cli: str
    path: Path
    data: dict[str, Any] = field(repr=False)
    changed: float | None = None
    readable: bool = False

    @classmethod
    def read(cls, row: WorkflowCli) -> Settings:
        """Use the configured home, refusing links below it and malformed files."""
        return cls.read_home(row.name, row.home())

    @classmethod
    def read_home(cls, cli: str, home_dir: Path) -> Settings:
        """Read *cli*'s `standardenvs.json` from *home_dir* without the CLI registry."""
        root = resolve_chosen_root(home_dir)
        path = root / "standardenvs.json"
        try:
            with open_confined_bytes(path, root=root) as stream:
                info = os.fstat(stream.fileno())
                data = json.load(stream)
        except FileNotFoundError:
            return cls(cli, path, {})
        except (ValueError, RecursionError) as exc:
            from ge_cli import _push

            raise _push.PushRefused(f"Invalid JSON in {path}") from exc
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("enabled", True), bool)
            or any(
                not isinstance(data[k], str)
                for k in ("agent_id", "workflow_id", "api_key", "api_url")
                if k in data
            )
        ):
            from ge_cli import _push

            raise _push.PushRefused(f"Invalid settings in {path}")
        # Review #4417 (5038859977), not built (Code rule 14): refusing readable
        # files would stop hand-written configs under umask 022 (0644). `se` writes
        # key files 0600, `status` warns and names `chmod 600`, and README says so.
        return cls(cli, path, data, info.st_ctime, bool(info.st_mode & 0o044))

    @property
    def key(self) -> str:
        """Return the inline credential if the user supplied one."""
        return str(self.data.get("api_key", "")).strip()

    def has_inline_key(self, workflow: str) -> bool:
        """Whether this file supplies an inline key for *workflow* or an invalid ID."""
        if not self.key:
            return False
        try:
            return str(UUID(self.data["workflow_id"])) == workflow
        except (KeyError, ValueError):
            return True

    @property
    def seat(self) -> str | None:
        """A terminal seat overrides this CLI's default."""
        return os.environ.get("SE_WORKFLOW_SEAT") or self.data.get("agent_id") or None

    def boundaries(self, project: Path) -> tuple[tuple[float, ...], bool]:
        """Compute switch boundaries for *project* without importing projections."""
        times, damaged = off_boundaries(project)
        return _apply_settings_cutoff(
            self.changed, self.data.get("enabled", True), times, damaged
        ), damaged

    def periods(self, project: Path) -> TracingPeriods:
        """Discard unsent work through the latest edit, retaining project off spans."""
        from ge_cli_core.claude_code_projection import TracingPeriods

        history = off_periods(project)
        times = _apply_settings_cutoff(
            self.changed,
            self.data.get("enabled", True),
            history.boundaries,
            history.damaged,
        )
        if times == history.boundaries:
            return history
        return TracingPeriods(times)


class Connection(NamedTuple):
    """One selected workflow and its configuration sources."""

    project: Path
    workflow: str
    source: str
    settings: Settings | None

    def credentials(self) -> Credentials:
        """Choose a workflow key and address together, keeping both keys for masking."""
        from ge_cli import _push

        settings = self.settings
        inline = settings.key if settings else ""
        data = settings.data if settings else {}
        try:
            use_file = bool(inline and str(UUID(data["workflow_id"])) == self.workflow)
        except (KeyError, ValueError) as exc:
            raise _push.PushRefused("Invalid workflow_id for api_key") from exc
        try:
            saved = read_confined_text(key_path(self.workflow), root=home()).strip()
        except (OSError, ValueError):
            saved = ""
        try:
            login = _push.load_login()
        except _push.PushRefused:
            login = None
        return Credentials(
            inline if use_file else saved,
            data.get("api_url") if use_file else login.url if login else None,
            use_file,
            login is not None,
            (inline, saved, login.key if login and isinstance(login.key, str) else ""),
        )

    def endpoint(self, auth: Credentials) -> str:
        """Validate the selected address before using either workflow credential."""
        from ge_cli import _push

        if not auth.key:
            raise _push.PushRefused("no key")
        if not auth.signed_in and not auth.inline:
            raise _push.PushRefused("not signed in: run se auth")
        url = workflow_url(auth.address, self.workflow)
        if (
            self.settings
            and not auth.inline
            and "api_url" in self.settings.data
            and workflow_url(self.settings.data["api_url"], self.workflow) != url
        ):
            raise _push.PushRefused("api_url differs from the signed-in address")
        return url


@dataclass(frozen=True, repr=False)
class Credentials:
    """The selected transport and the secrets that must stay out of output."""

    key: str
    address: str | None
    inline: bool
    signed_in: bool
    secrets: tuple[str, ...] = field(compare=False)

    def redact(self, text: str) -> str:
        """Remove configured keys from status text, even short fixture values."""
        for value in sorted(self.secrets, key=len, reverse=True):
            if value:
                text = text.replace(value, "[redacted]")
        return text


def connection(cwd: Path, settings: Settings | None = None) -> Connection:
    """Select the environment, nearest project file or CLI default in that order."""
    require_supported()
    path = project_config(cwd)
    if value := os.environ.get("SE_WORKFLOW_ID"):
        source = "SE_WORKFLOW_ID"
    elif settings and not path.exists():
        source = str(settings.path)
        value = settings.data["workflow_id"]
    else:
        source = str(path)
        value = json.loads(read_confined_text(path, root=path.parent.parent))[
            "workflow_id"
        ]
    if not isinstance(value, str):
        raise ValueError("workflow ID must be a string")
    return Connection(project_for(path), str(UUID(value)), source, settings)


def marker(project: Path) -> Path:
    """Return the per-user off marker for a project."""
    digest = hashlib.sha256(os.fsencode(str(project.resolve()))).hexdigest()
    return home() / "off" / digest


def run_name() -> str:
    """Treat an empty run override like an unset one on both routes."""
    return os.environ.get("SE_WORKFLOW_RUN", "").strip()


def lane_name() -> str:
    """Strip lane overrides before selecting the default lane."""
    return os.environ.get("SE_WORKFLOW_LANE", "").strip()


# A finite JSON boundary earlier than any representable transcript timestamp.
_ALL_PAST = -sys.float_info.max
HISTORY_REPAIR = (
    "Invalid tracing history. Run se workflow off, then se workflow connect."
)


def off_boundaries(project: Path) -> tuple[tuple[float, ...], bool]:
    """Read ordered switch times and whether the history marker is damaged."""
    path = marker(project)
    try:
        with path.open() as stream:
            raw = stream.read().strip()
            if raw == "off":
                return (os.fstat(stream.fileno()).st_mtime,), False
        values = json.loads(raw)["boundaries"]
        if (
            isinstance(values, list)
            and values
            and all(type(v) in (int, float) and math.isfinite(v) for v in values)
            and all(a <= b for a, b in pairwise(values))
        ):
            return tuple(values), False
    except FileNotFoundError:
        return (), False
    except (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError):
        pass
    return (_ALL_PAST,), True


def off_periods(project: Path) -> TracingPeriods:
    """Read ordered switch times or disable tracing until the history is repaired."""
    from ge_cli_core.claude_code_projection import TracingPeriods

    boundaries, damaged = off_boundaries(project)
    return TracingPeriods(boundaries, damaged=damaged)


@contextmanager
def tracing_switch(project: Path, *, off: bool) -> Iterator[None]:
    """Validate before changing the connection, then switch after a successful write."""
    import fcntl

    from ge_cli import _push

    path = marker(project)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        periods = off_periods(project)
        if periods.damaged and not off:
            raise _push.PushRefused(HISTORY_REPAIR)
        yield
        times = periods.boundaries
        now = time.time()
        if periods.damaged or (times and now < times[-1]):
            # Keep the latest known time through a second switch on the slower clock.
            until = max(now, times[-1])
            times = (_ALL_PAST, until, until) if off else (_ALL_PAST, until)
        elif periods.off != off:
            times = (*times, now)
        else:
            return
        write_state(path, {"boundaries": times})


def reset_from_boundaries(times: tuple[float, ...]) -> float | None:
    """Return the end of a discarded history from raw switch boundaries."""
    return times[1] if len(times) > 1 and times[0] == _ALL_PAST else None


def _apply_settings_cutoff(
    changed: float | None, enabled: bool, times: tuple[float, ...], damaged: bool
) -> tuple[float, ...]:
    """Fold a settings file edit or pause into *times* using pure stdlib math."""
    if changed is None or damaged:
        return times
    if not enabled:
        return (_ALL_PAST,)
    # An off/on pair between hooks leaves only the final edit time.
    cutoff = math.nextafter(changed, math.inf)
    if (reset := reset_from_boundaries(times)) is not None and reset >= cutoff:
        return times
    remaining = tuple(t for t in times if t > cutoff)
    if (len(times) - len(remaining)) % 2:
        remaining = (cutoff, *remaining)
    return (_ALL_PAST, cutoff, *remaining)


def reset_time(periods: TracingPeriods) -> float | None:
    """Return the end of a discarded history, if there was one."""
    return reset_from_boundaries(periods.boundaries)


def key_path(workflow_id: str) -> Path:
    """Return the private key file for a normalized workflow UUID."""
    return home() / "keys" / workflow_id


_INVALID_ADDRESS = "invalid API address"


def _workflow_base_url(value: object) -> str:
    """Require text without query or fragment delimiters and trim trailing slashes."""
    from ge_cli import _push

    if not isinstance(value, str) or "?" in value or "#" in value:
        raise _push.PushRefused(_INVALID_ADDRESS)
    return value.rstrip("/")


def display_address(base_url: object) -> str:
    """Show the API host, port and path without userinfo."""
    from ge_cli import _push

    try:
        parts = urlsplit(_workflow_base_url(base_url))
    except (_push.PushRefused, ValueError):
        return _INVALID_ADDRESS
    if not parts.hostname:
        return _INVALID_ADDRESS
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()


def workflow_url(base_url: object, workflow_id: str) -> str:
    """Validate *base_url* and return the workflow endpoint URL."""
    from ge_cli import _push

    address = _workflow_base_url(base_url)
    try:
        _push.check_url(address)
    except _push.PushRefused as exc:
        message = str(exc).replace(address, display_address(address), 1)
        raise _push.PushRefused(message) from exc
    except ValueError as exc:
        raise _push.PushRefused(_INVALID_ADDRESS) from exc
    return f"{address}/workflows/{workflow_id}"


def workflow_headers(key: str) -> dict[str, str]:
    """Return the bearer authorization header for a workflow API key."""
    return {"Authorization": f"Bearer {key}"}


def sessions(project: Path, workflow_id: str) -> list[tuple[Path, dict[str, Any]]]:
    """Read this project's persisted sessions for the connected workflow."""
    result = []
    for path in (home() / "sessions").glob("*.json"):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (
            isinstance(state, dict)
            and state.get("project") == str(project.resolve())
            and state.get("workflow_id") == workflow_id
        ):
            result.append((path, state))
    return result


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically replace private state while the caller holds its lock."""
    replace_file(path, json.dumps(state))


def replace_file(path: Path, content: str, *, mode: int = 0o600) -> None:
    """Replace a file whole, through a temporary name nothing else can have."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
