"""Persist workflow session state and project-specific settings."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

from ge_cli._entry import config_dirs
from ge_cli_core.harbor.safe_read import (
    linked_path,
    open_confined_bytes,
    read_confined_text,
    resolve_chosen_root,
)

if TYPE_CHECKING:
    from ge_cli._workflow_cli import WorkflowCli
    from ge_cli_core.claude_code_projection import TracingPeriods


PERMANENT_REFUSALS = frozenset({401, 403, 413, 422})

#: Sent with a run's end, these say that the run is over (ADR-0093). Without them the
#: end is a plain one, which starts nothing.
RUN_ENDED: Mapping[str, Any] = {"type": "workflow.run.ended", "version": 1}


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
    """The folders of `_entry.config_dirs`, as paths."""
    return [Path(folder) for folder in config_dirs()]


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

    def has_key(self, workflow: str) -> bool:
        """Whether the environment, this file or `connect` supplies a key to try."""
        return (
            bool(environment_pair()[0])
            or self.has_inline_key(workflow)
            or key_path(workflow).is_file()
        )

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
        given, given_address = environment_pair()
        try:
            use_file = bool(
                inline and not given and str(UUID(data["workflow_id"])) == self.workflow
            )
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
        if given:
            chosen = given, given_address or None, KEY_VARIABLE, URL_VARIABLE
        elif use_file and settings:
            chosen = inline, data.get("api_url"), str(settings.path), str(settings.path)
        else:
            source = "saved by connect" if saved else "missing"
            chosen = saved, login.url if login else None, source, "se auth"
        login_key = login.key if login and isinstance(login.key, str) else ""
        return Credentials(
            *chosen,
            paired=bool(given or use_file),
            signed_in=login is not None,
            secrets=(given, inline, saved, login_key),
        )

    def endpoint(self, auth: Credentials) -> str:
        """Validate the selected address before using either workflow credential."""
        from ge_cli import _push

        if not auth.key:
            raise _push.PushRefused("no key")
        if not auth.signed_in and not auth.paired:
            raise _push.PushRefused("not signed in: run se auth")
        check_environment(auth.address, self.workflow)
        url = workflow_url(auth.address, self.workflow)
        if (
            self.settings
            and not auth.paired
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
    key_source: str
    address_source: str
    paired: bool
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


def trimmed(name: str | None) -> str:
    """A run or lane name as every route reads it and the server stores it: without
    the space around it, and empty when there is none."""
    return (name or "").strip()


def run_name() -> str:
    """Treat an empty run override like an unset one on both routes."""
    return trimmed(os.environ.get("SE_WORKFLOW_RUN"))


def lane_name() -> str:
    """Strip lane overrides before selecting the default lane."""
    return trimmed(os.environ.get("SE_WORKFLOW_LANE"))


def _named_lane(data: object) -> str:
    """The lane a connection file's JSON names, or none."""
    # Review, not built: "check the name here". `connect` checks it, the server refuses
    # a hand edit (422) and `status` shows that; `SE_WORKFLOW_LANE` is unchecked too.
    value = data.get("lane") if isinstance(data, dict) else None
    return trimmed(value) if isinstance(value, str) else ""


def configured_lane(connection: Connection) -> tuple[str, str]:
    """The lane a new run takes and where it is named: the variable, the project file,
    the tool's settings file, else the server's default."""
    if lane := lane_name():
        return lane, "SE_WORKFLOW_LANE"
    # Review, invalid: "a file's lane reaches another workflow". Ruled (STA-1456):
    # a lane names a machine or process, and `status` prints the file it came from.
    path = connection.project / ".se" / "workflow.json"
    # `SE_WORKFLOW_ID` can name the workflow while this file is absent or unreadable.
    with suppress(OSError, ValueError):
        saved = json.loads(read_confined_text(path, root=connection.project))
        if lane := _named_lane(saved):
            return lane, str(path)
    settings = connection.settings
    if settings and (lane := _named_lane(settings.data)):
        return lane, str(settings.path)
    return "default", "default"


def run_lane(connection: Connection, cli: str, session: str, named_run: str) -> str:
    """The lane to send to: the variable, else the one a file or the default gave this
    session's run before, else the configured one, so a file edit cannot split a run."""
    if lane := lane_name():
        return lane
    lane, _ = configured_lane(connection)
    project, workflow = connection.project, connection.workflow
    if lead_path(workflow, lane, cli, session, named_run=named_run).is_file():
        return lane
    # `done` renames an unnamed run, so match by `named`, which 0.2.1 did not keep.
    kept = [
        (path, row)
        for path, row in _routes(project, workflow)
        if (row.get("cli"), row.get("session")) == (cli, session)
        # The variable's lane stays with its process; old records kept no flag.
        and not row.get("lane_from_variable", _lane_key(row.get("lane")) != "default")
        and (
            row.get("run") == named_run
            if named_run
            else not row.get("named", row.get("run") != session)
        )
    ]
    if not kept:
        return lane
    latest = max(kept, key=lambda item: item[0].stat().st_mtime)
    return _lane_key(latest[1].get("lane"))


KEY_VARIABLE, URL_VARIABLE = "SE_WORKFLOW_KEY", "SE_WORKFLOW_URL"


def environment_pair() -> tuple[str, str]:
    """Return the key and address overrides, with a blank one like an unset one."""
    key, address = (os.environ.get(n, "").strip() for n in (KEY_VARIABLE, URL_VARIABLE))
    return key, address


def check_environment(address: object, workflow_id: str) -> None:
    """Refuse an environment key with no address of its own, and an environment
    address that is not *address*, the one the key in use was set with."""
    from ge_cli import _push

    key, given = environment_pair()
    if key and not given:
        raise _push.PushRefused(f"set {URL_VARIABLE} with {KEY_VARIABLE}")
    if (
        given
        and not key
        and workflow_url(given, workflow_id) != workflow_url(address, workflow_id)
    ):
        raise _push.PushRefused(f"{URL_VARIABLE} differs from the key's own address")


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


def api_url(base_url: object, route: str) -> str:
    """Validate *base_url* and return the URL of *route* on it."""
    from ge_cli import _push

    address = _workflow_base_url(base_url)
    try:
        _push.check_url(address)
    except _push.PushRefused as exc:
        message = str(exc).replace(address, display_address(address), 1)
        raise _push.PushRefused(message) from exc
    except ValueError as exc:
        raise _push.PushRefused(_INVALID_ADDRESS) from exc
    return f"{address}/{route}"


def workflow_url(base_url: object, workflow_id: str) -> str:
    """Validate *base_url* and return the workflow endpoint URL."""
    return api_url(base_url, f"workflows/{workflow_id}")


def workflow_headers(key: str) -> dict[str, str]:
    """Return the bearer authorization header for a workflow API key."""
    return {"Authorization": f"Bearer {key}"}


def _project_rows(
    folder: str, project: Path, workflow_id: str
) -> list[tuple[Path, dict[str, Any]]]:
    """Read this project's persisted JSON rows in *folder* for *workflow_id*."""
    resolved = str(project.resolve())
    result = []
    for path in (home() / folder).glob("*.json"):
        try:
            row = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (
            isinstance(row, dict)
            and row.get("project") == resolved
            and row.get("workflow_id") == workflow_id
        ):
            result.append((path, row))
    return result


def sessions(project: Path, workflow_id: str) -> list[tuple[Path, dict[str, Any]]]:
    """Read this project's persisted sessions for the connected workflow."""
    return _project_rows("sessions", project, workflow_id)


def digest(*names: str) -> str:
    """Keep user-provided names out of private workflow state paths."""
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def lead_path(
    workflow_id: str, lane: str, cli: str, session_id: str, *, named_run: str = ""
) -> Path:
    """Return the per-CLI-session lead routing record path."""
    key = digest(workflow_id, lane, named_run or session_id, cli, session_id)
    return home() / "leads" / f"{key}.json"


def lead_folder(path: Path) -> Path:
    """Return the lock and wake directory shared by a lead and its Run 1 checkpoint."""
    return home() / "sessions" / path.stem


def leads(project: Path, workflow_id: str) -> list[tuple[Path, dict[str, Any]]]:
    """Read this project's lead routing records for the connected workflow."""
    return _project_rows("leads", project, workflow_id)


type _EndRows = list[tuple[Path, dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class EndTarget:
    """The run chosen by `se workflow done` and its leads or older checkpoints."""

    run: str
    lane: str | None
    leads: _EndRows


def _lane_key(lane: object) -> str:
    """Normalize an empty or missing lane name to the server default."""
    return lane if isinstance(lane, str) and lane else "default"


def stored_runs(project: Path, workflow_id: str, lane: str | None) -> set[str]:
    """Return runs with an acknowledged batch from any session in this lane."""
    return {
        row["run"]
        for _, row in sessions(project, workflow_id)
        if isinstance(row.get("last_batch"), int)
        and row["last_batch"] > 0
        and isinstance(row.get("run"), str)
        and _lane_key(row.get("lane")) == _lane_key(lane)
    }


def _routes(project: Path, workflow_id: str) -> _EndRows:
    """Lead records, and the checkpoints of sessions that sent before those existed."""
    routes = leads(project, workflow_id)
    routed = {path.name for path, _ in routes}
    routes.extend(
        (path, r)
        for path, r in sessions(project, workflow_id)
        if path.name not in routed
        and "start_offset" not in r
        and r.get("last_sent_at")
        and not r.get("parent_session")
        and isinstance(r.get("run"), str)
        and r["run"]
    )
    return routes


def _pick_group(
    groups: dict[tuple[str, str], _EndRows],
    wanted_lane: str,
    *,
    unknown: bool = False,
) -> tuple[str, str | None]:
    """Require a single run group and return its name and lane."""
    from ge_cli import _push

    if not groups:
        raise _push.PushRefused("no run to end")
    if len(groups) > 1 or unknown:
        reason = "unknown conversation" if unknown else "more than one open run"
        lines = [f"{reason}; set SE_WORKFLOW_RUN to choose one:"]
        for (lane, run), items in sorted(groups.items()):
            clis = sorted({str(r.get("cli") or "unknown") for _, r in items})
            lines.append(f"  - {run} ({', '.join(clis)}, lane {lane})")
        raise _push.PushRefused("\n".join(lines))
    lane, run = next(iter(groups))
    return run, wanted_lane or (None if lane == "default" else lane)


def select_run_to_end(
    project: Path,
    workflow_id: str,
    *,
    cli: str | None = None,
    clis: Mapping[str, WorkflowCli],
    configured: str,
    own: bool = False,
) -> EndTarget:
    """Pick the run to end by name, calling session, or sole open run.
    With *own*, only a run of the session this shell names is picked."""
    from ge_cli import _push

    wanted_lane = lane_name()
    routes = _routes(project, workflow_id)

    def target(run: str, lane: str | None) -> EndTarget:
        """Select participants and leads still holding this run's report after a cut."""
        key = _lane_key(lane)
        matched = [
            item
            for item in routes
            if _lane_key(item[1].get("lane")) == key
            and (item[1].get("run") == run or run in item[1].get("end_outcomes", {}))
        ]
        return EndTarget(run, None if key == "default" else key, matched)

    named = "" if own else run_name()
    lead_rows = [
        item
        for item in routes
        if (cli is None or item[1].get("cli") == cli)
        and (not wanted_lane or _lane_key(item[1].get("lane")) == wanted_lane)
    ]
    rows = [clis[cli]] if cli and cli in clis else list(clis.values())
    unknown = False
    env_matches = []
    for row in rows:
        for var in row.session_env_vars:
            if value := os.environ.get(var, "").strip():
                env_matches.append((row.name, value, var == row.child_env))
                break
    if env_matches:
        by_run: dict[tuple[str, str], _EndRows] = {}
        for cname, sid, child in env_matches:
            unknown |= child
            for item in lead_rows:
                meta = item[1]
                if meta.get("cli") != cname:
                    continue
                linked = child and sid in meta.get("files", {})
                if linked and meta.get("seq", 1) > 1:
                    lane = _lane_key(meta.get("lane"))
                    identity = digest(workflow_id, lane, meta["run"], cname, sid)
                    linked = (home() / "sessions" / f"{identity}.json").is_file()
                if meta.get("session") == sid or linked:
                    key = (_lane_key(meta.get("lane")), str(meta["run"]))
                    by_run.setdefault(key, []).append(item)
        if named:
            # This shell's session's own record, else the variable's or the file's lane.
            kept = sorted(lane for lane, run in by_run if run == named)
            own_lane = kept[0] if kept and configured not in kept else configured
            return target(named, own_lane)
        if len(by_run) > 1:
            by_run = {
                k: v
                for k, v in by_run.items()
                if any(not r.get("done") and not r.get("ended") for _, r in v)
            } or by_run
            # Records in two lanes: the configured one picks.
            by_run = {k: v for k, v in by_run.items() if k[0] == configured} or by_run
        if by_run:
            return target(*_pick_group(by_run, wanted_lane))
        if len(env_matches) == 1 and not unknown:
            return target(env_matches[0][1], configured)

    if named:
        return target(named, configured)
    if own:
        raise _push.PushRefused("no run of this session")
    open_groups: dict[tuple[str, str], _EndRows] = {}
    for path, meta in lead_rows:
        run = meta.get("run")
        if (
            isinstance(run, str)
            and run
            and not meta.get("done")
            and not meta.get("ended")
        ):
            open_groups.setdefault((_lane_key(meta.get("lane")), run), []).append(
                (path, meta)
            )
    return target(*_pick_group(open_groups, wanted_lane, unknown=unknown))


def page_run(
    project: Path,
    workflow_id: str,
    *,
    cli: str | None,
    clis: Mapping[str, WorkflowCli],
    configured: str,
) -> tuple[str, str] | None:
    """The run and server ID `status` links: this shell's session's, else
    `SE_WORKFLOW_RUN`'s, else the last batch's. None until a batch stored an ID."""
    from ge_cli import _push

    rows = [row for _, row in sessions(project, workflow_id)]
    chosen = [clis[cli]] if cli else clis.values()
    run, lane = run_name(), lane_name()
    if any(os.environ.get(v, "").strip() for c in chosen for v in c.session_env_vars):
        # Not by name first: a shared process's hooks drop that variable.
        try:
            own = select_run_to_end(
                project,
                workflow_id,
                cli=cli,
                clis=clis,
                configured=configured,
                own=True,
            )
        except _push.PushRefused:
            return None
        run, lane = own.run, own.lane or ""
    elif run:
        # Review, invalid: "find the run's lane in lead records". Ruled (STA-1456): no
        # search of other sessions'; with no lane in a file this is what it was before.
        lane = configured
    else:
        # Review, shown invalid: "raw `lane` here". `_lane_key` keeps a non-empty lane.
        sent = [
            r
            for r in rows
            if r.get("last_sent_at")
            and (not cli or r.get("cli") == cli)
            and (not lane or _lane_key(r.get("lane")) == lane)
        ]
        last = max(sent, key=lambda r: str(r["last_sent_at"]), default={})
        run, lane = str(last.get("run")), str(last.get("lane") or "")
    for r in rows:
        if r.get("run") == run and _lane_key(r.get("lane")) == _lane_key(lane):
            with suppress(ValueError):
                return run, str(UUID(str(r.get("run_id"))))
    return None


@contextmanager
def locked_leads(
    target: EndTarget,
) -> Iterator[tuple[_EndRows, _EndRows, dict[str, Any] | None]]:
    """Lock senders and return the saved report apart from writable participants."""
    import fcntl

    rows = []
    legacy = []
    saved = None
    with ExitStack() as locks:
        for path, _ in sorted(target.leads, key=lambda item: item[0].stem):
            folder = lead_folder(path)
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock = locks.enter_context((folder / "send").open("a"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            meta = json.loads(path.read_text())
            if saved is None:
                saved = meta.get("end_outcomes", {}).get(target.run)
            if meta.get("run") == target.run:
                if path.parent.name == "sessions":
                    legacy.append((path, meta))
                else:
                    rows.append((path, meta))
        yield rows, legacy, saved


def clear_pending_end(meta: dict[str, Any], run: str) -> None:
    """Forget one end and its report, keeping later cuts on the same lead."""
    if run in meta.get("end_pending", []):
        meta["end_pending"].remove(run)
        meta.get("end_outcomes", {}).pop(run, None)


def lead_position(meta: dict[str, Any]) -> int | None:
    """Snapshot the same concatenated log that Session.read advances through."""
    try:
        root = Path(meta["root"])
        logs = meta.get("files", {}).get(meta["session"]) or [meta["file"]]
        size = 0
        for log in logs:
            with open_confined_bytes(root / log, root=root) as stream:
                size += stream.seek(0, os.SEEK_END)
        return size
    except (KeyError, OSError, ValueError):
        return None


def ended_named_run(project: Path, workflow_id: str, lane: str | None) -> str | None:
    """Return the `SE_WORKFLOW_RUN` name when local state marks it ended in *lane*."""
    named = run_name()
    target_lane = _lane_key(lane)
    if named and any(
        meta.get("run") == named
        and _lane_key(meta.get("lane")) == target_lane
        and meta.get("done")
        for _, meta in leads(project, workflow_id)
    ):
        return named
    return None


def write_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically replace private state while the caller holds its lock."""
    replace_file(path, json.dumps(state))


def replace_file(path: Path, content: str | bytes, *, mode: int = 0o600) -> None:
    """Replace a file whole, through a temporary name nothing else can have.
    Bytes are written as given and synced to disk first."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(fd, "wb" if isinstance(content, bytes) else "w") as handle:
            handle.write(content)
            if isinstance(content, bytes):
                handle.flush()
                os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
