"""`se sandbox schedule`: create, list, inspect, update, remove and run schedules."""

from __future__ import annotations

import json
from typing import Annotated, Any

import httpx
import typer

from ge_cli import COMMAND, _push, _sandbox, _sandbox_mcp, _sandbox_template
from ge_cli_core.sandbox_manifest import SandboxInvalid, duration

app = typer.Typer(help="Manage sandbox schedules.", no_args_is_help=True)

_NETWORKS = ("open", "list", "off")
_ON_TIMEOUT = ("stop", "delete")
_NO_SANDBOXES = "This server does not run sandboxes."

_SetupArg = Annotated[str, typer.Argument(metavar="SETUP", help="Setup name or id.")]
_OptSetupArg = Annotated[
    str | None, typer.Argument(metavar="SETUP", help="Setup name or id.")
]
_ScheduleIdArg = Annotated[
    str, typer.Argument(metavar="SCHEDULE_ID", help="Schedule id.")
]
_CronReqOption = Annotated[
    str,
    typer.Option(
        "--cron",
        help="5-field cron expression (minute, hour, day, month, weekday).",
    ),
]
_CronOption = Annotated[
    str | None,
    typer.Option(
        "--cron",
        help="5-field cron expression (minute, hour, day, month, weekday).",
    ),
]
_TimezoneOption = Annotated[
    str | None, typer.Option("--timezone", help="IANA timezone name, such as UTC.")
]
_EnabledOpt = Annotated[
    bool | None,
    typer.Option("--enabled/--no-enabled", help="Turn the schedule on or off."),
]
_PromptOption = Annotated[
    str | None, typer.Option("--prompt", help="Text for the start command.")
]
_TypeOption = Annotated[
    str | None, typer.Option("--type", help=f"Size: {', '.join(_sandbox._SIZES)}.")
]
_TtlOption = Annotated[
    str | None, typer.Option("--ttl", help="How long it runs, such as 90m or 24h.")
]
_NetworkOption = Annotated[
    str | None, typer.Option("--network", help="Network setting: open, list or off.")
]
_McpOption = Annotated[
    list[str] | None,
    typer.Option("--static-mcp", help="MCP server. Repeat; replaces the setup's."),
]
_SecretOption = Annotated[
    list[str] | None,
    typer.Option("--secret", help="Secret to give it. Repeat; replaces the setup's."),
]
_PrivilegedOption = Annotated[
    bool | None,
    typer.Option(
        "--privileged/--no-privileged",
        help="Run the container privileged or not; the setup decides without either.",
    ),
]
_OnTimeoutOption = Annotated[
    str | None,
    typer.Option(
        "--on-timeout",
        help=(
            "At the time limit, stop keeps it (a stopped sandbox still costs a "
            "little) and delete saves its files and deletes it. Left out, the "
            "setup's own choice stands."
        ),
    ),
]
_OrgOption = Annotated[
    str | None, typer.Option("--org", help="Organization id; only its schedules.")
]
_QuietOption = Annotated[
    bool, typer.Option("--quiet", "-q", help="Print schedule ids only.")
]
_ForceOption = Annotated[
    bool, typer.Option("--force", "-f", help="Delete without asking.")
]
_JsonOption = Annotated[bool, typer.Option("--json", help="Emit JSON.")]


def _request(
    method: str,
    path: str,
    *,
    login: _push.Login | None = None,
    client: httpx.Client | None = None,
    **kwargs: Any,
) -> Any:
    """Call `/sandbox-schedules`, turning an unrouted 404 into the standard sentence."""
    try:
        return _sandbox.request(method, path, login=login, client=client, **kwargs)
    except _sandbox.Refused as exc:
        is_schedule_path = path == "/sandbox-schedules" or path.startswith(
            "/sandbox-schedules/"
        )
        if (
            exc.status == 404
            and is_schedule_path
            and str(exc) in ("Not Found", "HTTP 404")
        ):
            raise _sandbox.Refused(_NO_SANDBOXES, 404) from None
        raise


def _check_uuid(value: str, label: str) -> str:
    """Return lowercase canonical UUID text or refuse with a clear label."""
    parsed = _sandbox._uuid_str(value.lower())
    if parsed is None:
        raise _push.PushRefused(f"{label} must be a UUID")
    return parsed


def _check_cron(value: str) -> str:
    """Refuse anything other than a 5-field cron expression."""
    if len(value.split()) != 5:
        raise _push.PushRefused(
            "use 5 fields: minute, hour, day of month, month, day of week"
        )
    return value


def _check_overrides(overrides: dict[str, Any]) -> None:
    """Refuse invalid size, TTL, network or on-timeout override values."""
    if "size" in overrides and overrides["size"] not in _sandbox._SIZES:
        allowed = ", ".join(_sandbox._SIZES)
        raise _push.PushRefused(f"size must be one of {allowed}")
    if "stop_after" in overrides:
        try:
            duration(overrides["stop_after"])
        except SandboxInvalid as exc:
            raise _push.PushRefused(str(exc)) from None
    if "network" in overrides and overrides["network"] not in _NETWORKS:
        allowed = ", ".join(_NETWORKS)
        raise _push.PushRefused(f"network must be one of {allowed}")
    if "on_timeout" in overrides and overrides["on_timeout"] not in _ON_TIMEOUT:
        allowed = ", ".join(_ON_TIMEOUT)
        raise _push.PushRefused(f"on-timeout must be one of {allowed}")


def _flag_overrides(
    *,
    size: str | None,
    ttl: str | None,
    network: str | None,
    static_mcp: list[str] | None,
    secret: list[str] | None,
    privileged: bool | None,
    on_timeout: str | None,
) -> dict[str, Any]:
    """Build the override dictionary from supplied flags, keeping explicit false."""
    given = {
        "size": size,
        "stop_after": ttl,
        "network": network,
        "mcp": static_mcp,
        "secrets": secret,
        "privileged": privileged,
        "on_timeout": on_timeout,
    }
    overrides = {key: value for key, value in given.items() if value is not None}
    _check_overrides(overrides)
    return overrides


def _find_schedule(
    schedule_id: str, *, login: _push.Login, client: httpx.Client
) -> dict[str, Any]:
    """Find one schedule in `GET /sandbox-schedules`, or exit 2 if missing."""
    wanted = _check_uuid(schedule_id, "schedule id")
    rows = _request("GET", "/sandbox-schedules", login=login, client=client)
    for row in rows:
        if row["schedule_id"].lower() == wanted:
            return dict(row)
    raise _push.PushRefused(f"no schedule with id {_sandbox._cell(wanted)}")


def _owner_label(owner_key: str) -> str:
    """Render an `owner_key` as `you` or `organization <id>`."""
    if owner_key.startswith("user:"):
        return "you"
    if owner_key.startswith("org_member:"):
        return f"organization {_sandbox._cell(owner_key.removeprefix('org_member:'))}"
    return _sandbox._cell(owner_key)


def _format_override_value(value: Any) -> str:
    """Render one override value compactly for `schedule inspect`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return f"[{', '.join(_sandbox._cell(item) for item in value)}]"
    return _sandbox._cell(value)


def _print_schedule_summary(
    action: str, row: dict[str, Any], setup_name: str | None = None
) -> None:
    """Print a concise summary after creating or updating a schedule."""
    setup_label = setup_name if setup_name is not None else row["setup_id"]
    typer.echo(f"{action} schedule {_sandbox._cell(row['schedule_id'])}")
    fields = [
        ("Setup", _sandbox._cell(setup_label)),
        ("Cron", f"{_sandbox._cell(row['cron'])} ({_sandbox._cell(row['timezone'])})"),
        ("Enabled", "yes" if row["enabled"] else "no"),
        ("Next run", _sandbox._format_timestamp(row.get("next_run_at"))),
    ]
    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        typer.echo(f"{label.ljust(width)}  {value}")


def _personal_mcp_servers(
    effective_mcp: list[str],
    user_id: str,
    login: _push.Login,
    client: httpx.Client,
) -> list[tuple[str, str]]:
    """Return sorted `(name, key)` pairs for the caller's own MCP connections."""
    data = _sandbox_mcp._connections(login, client)
    connections = _sandbox._field(data, "connections")
    servers = _sandbox._field(data, "servers")
    display = {spec["key"]: spec["name"] for spec in servers}
    personal_key = f"user:{user_id}"
    found = [
        (display.get(key, key), key)
        for key in dict.fromkeys(effective_mcp)
        if any(
            row["server"] == key and row["owner_key"] == personal_key
            for row in connections
        )
    ]
    return sorted(found)


def _confirm_personal_keys(
    setup: dict[str, Any],
    effective_names: list[str],
    explicit_names: list[str] | None,
    *,
    action: str,
    login: _push.Login,
    client: httpx.Client,
    always_warn_and_ask: bool = False,
    effective_mcp: list[str] | None = None,
    explicit_mcp: list[str] | None = None,
) -> list[str]:
    """Confirm personal keys and MCP connections; return selected personal keys."""
    org_id, org_name = _sandbox._workspace(login, client)
    is_own = org_id is None and setup.get("organization_id") is None
    mcp_names = list(effective_mcp or ()) if org_id is None and not is_own else []
    if is_own or (not effective_names and not mcp_names):
        return []
    user_id = _push.whoami(login, client)
    personal_key = f"user:{user_id}"
    personal: list[str] = []
    if effective_names:
        params = {"organization_id": str(org_id)} if org_id else None
        preview = _sandbox.request(
            "GET", "/sandbox-secrets", login=login, client=client, params=params
        )
        entries = _sandbox._field(preview, "entries")
        personal = sorted(
            {
                name
                for name in effective_names
                if any(
                    entry["name"] == name
                    and entry["selected"]
                    and entry["owner_key"] == personal_key
                    for entry in entries
                )
            }
        )
    explicit = set(explicit_names or ())
    unconfirmed_keys = [name for name in personal if name not in explicit]
    keys_to_warn = personal if always_warn_and_ask else unconfirmed_keys
    personal_servers = (
        _personal_mcp_servers(mcp_names, user_id, login, client) if mcp_names else []
    )
    explicit_servers = set(explicit_mcp or ())
    servers_to_warn = [
        item for item in personal_servers if item[1] not in explicit_servers
    ]
    if keys_to_warn or servers_to_warn:
        where = _sandbox._cell(org_name or "your organization") if org_id else None
        for name in keys_to_warn:
            label = _sandbox._cell(name)
            if where is not None:
                message = (
                    f"{label}: Members of {where} can use this while the sandbox runs."
                )
            else:
                message = (
                    f"{label}: Others can edit this setup, so they can use this "
                    "while the sandbox runs."
                )
            typer.echo(message, err=True)
        for display_name, _ in servers_to_warn:
            typer.echo(
                f"{_sandbox._cell(display_name)}: Others can edit this setup, so they "
                "can use this while the sandbox runs.",
                err=True,
            )
        if not _sandbox._is_tty():
            if unconfirmed_keys or servers_to_warn:
                flags = [
                    f"--secret {_sandbox._cell(name)}" for name in effective_names
                ] + [f"--static-mcp {_sandbox._cell(key)}" for key in mcp_names]
                raise _push.PushRefused(
                    f"cannot ask without a terminal, so nothing was {action}; "
                    f"add: {' '.join(flags)}"
                )
        else:
            if keys_to_warn and servers_to_warn:
                question = "Use your own keys and MCP connections?"
            elif servers_to_warn:
                question = "Use your own MCP connections?"
            else:
                question = "Use your own keys?"
            if not _sandbox._confirm(question):
                raise _push.PushRefused(f"nothing was {action}")
    return personal


def _setup_access(setup: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return `(manifest, access)` from a setup row."""
    revision = _sandbox._field(setup, "revision")
    manifest = _sandbox._field(revision, "manifest")
    access = _sandbox._field(manifest, "access")
    return manifest, access


@app.command("create")
def schedule_create(
    setup_target: _SetupArg,
    cron: _CronReqOption,
    timezone: Annotated[
        str, typer.Option("--timezone", help="IANA timezone name, such as UTC.")
    ] = "UTC",
    enabled: Annotated[
        bool,
        typer.Option("--enabled/--no-enabled", help="Turn the schedule on or off."),
    ] = True,
    prompt: _PromptOption = None,
    size: _TypeOption = None,
    ttl: _TtlOption = None,
    network: _NetworkOption = None,
    static_mcp: _McpOption = None,
    secret: _SecretOption = None,
    privileged: _PrivilegedOption = None,
    on_timeout: _OnTimeoutOption = None,
    as_json: _JsonOption = False,
) -> None:
    """Create a sandbox schedule for a saved setup."""
    with _sandbox._errors():
        _check_cron(cron)
        overrides = _flag_overrides(
            size=size,
            ttl=ttl,
            network=network,
            static_mcp=static_mcp,
            secret=secret,
            privileged=privileged,
            on_timeout=on_timeout,
        )
        login = _push.load_login()
        with _push.client() as http:
            setups = _sandbox.request(
                "GET", "/sandbox-setups", login=login, client=http
            )
            setup = _sandbox_template._pick(setup_target, setups, "no setup")
            _, access = _setup_access(setup)
            effective_secrets = (
                list(secret) if secret is not None else list(access["secrets"])
            )
            personal = _confirm_personal_keys(
                setup,
                effective_secrets,
                secret,
                action="saved",
                login=login,
                client=http,
                always_warn_and_ask=True,
            )
            body: dict[str, Any] = {
                "setup_id": setup["setup_id"],
                "cron": cron,
                "timezone": timezone,
                "enabled": enabled,
                "personal_secrets": personal,
            }
            if prompt is not None:
                body["prompt"] = prompt
            if overrides:
                body["overrides"] = overrides
            advice = f"the save may have landed; check `{COMMAND} sandbox schedule ls`"
            with _sandbox._unsure(advice):
                row = _request(
                    "POST",
                    "/sandbox-schedules",
                    login=login,
                    client=http,
                    json=body,
                )
    if as_json:
        typer.echo(json.dumps(row, indent=2))
    else:
        _print_schedule_summary("Created", row, setup["name"])


@app.command("ls")
def schedule_ls(
    quiet: _QuietOption = False,
    org: _OrgOption = None,
    as_json: _JsonOption = False,
) -> None:
    """List sandbox schedules you can manage."""
    with _sandbox._errors():
        organization = _sandbox._organization(org)
        login = _push.load_login()
        with _push.client() as http:
            rows = _request("GET", "/sandbox-schedules", login=login, client=http)
            names: dict[str, str] = {}
            if not quiet and not as_json and rows:
                setups = _sandbox.request(
                    "GET", "/sandbox-setups", login=login, client=http
                )
                names = {item["setup_id"]: item["name"] for item in setups}
    if organization:
        wanted_owner = f"org_member:{organization}"
        rows = [row for row in rows if row["owner_key"] == wanted_owner]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
    elif quiet:
        for row in rows:
            typer.echo(_sandbox._cell(row["schedule_id"]))
    elif not rows:
        typer.echo("No schedules.")
    else:
        cells: list[tuple[str, ...]] = [
            (
                _sandbox._cell(row["schedule_id"]),
                _sandbox._cell(names.get(row["setup_id"], row["setup_id"])),
                _sandbox._cell(row["cron"]),
                _sandbox._cell(row["timezone"]),
                "yes" if row["enabled"] else "no",
                _sandbox._format_timestamp(row.get("next_run_at")),
                _sandbox._cell(row.get("last_outcome") or "-"),
            )
            for row in rows
        ]
        headers = ("ID", "SETUP", "CRON", "TZ", "ENABLED", "NEXT RUN", "LAST OUTCOME")
        _sandbox._print_table(headers, cells)


@app.command("inspect")
def schedule_inspect(schedule_id: _ScheduleIdArg, as_json: _JsonOption = False) -> None:
    """Show one schedule's settings, next run and last outcome."""
    with _sandbox._errors():
        login = _push.load_login()
        with _push.client() as http:
            row = _find_schedule(schedule_id, login=login, client=http)
    if as_json:
        typer.echo(json.dumps(row, indent=2))
        return
    overrides = row.get("overrides") or {}
    override_text = (
        ", ".join(
            f"{_sandbox._cell(key)}={_format_override_value(value)}"
            for key, value in overrides.items()
        )
        or "none"
    )
    fields = [
        ("ID", _sandbox._cell(row["schedule_id"])),
        ("Setup", _sandbox._cell(row["setup_id"])),
        ("Owner", _owner_label(row["owner_key"])),
        ("Runs as", _sandbox._cell(row["user_id"])),
        ("Cron", _sandbox._cell(row["cron"])),
        ("Timezone", _sandbox._cell(row["timezone"])),
        ("Enabled", "yes" if row["enabled"] else "no"),
        ("Prompt", _sandbox._cell(row.get("prompt") or "-")),
        ("Overrides", override_text),
        ("Next run", _sandbox._format_timestamp(row.get("next_run_at"))),
        ("Last sandbox", _sandbox._cell(row.get("last_sandbox_id") or "-")),
        ("Last run", _sandbox._format_timestamp(row.get("last_run_at"))),
        ("Last outcome", _sandbox._cell(row.get("last_outcome") or "-")),
    ]
    width = max(len(label) for label, _ in fields)
    for label, value in fields:
        typer.echo(f"{label.ljust(width)}  {value}")


@app.command("update")
def schedule_update(
    schedule_id: _ScheduleIdArg,
    setup_target: _OptSetupArg = None,
    cron: _CronOption = None,
    timezone: _TimezoneOption = None,
    enabled: _EnabledOpt = None,
    prompt: _PromptOption = None,
    size: _TypeOption = None,
    ttl: _TtlOption = None,
    network: _NetworkOption = None,
    static_mcp: _McpOption = None,
    secret: _SecretOption = None,
    privileged: _PrivilegedOption = None,
    on_timeout: _OnTimeoutOption = None,
    as_json: _JsonOption = False,
) -> None:
    """Update a schedule; `--enabled`/`--no-enabled` alone keeps who it runs as."""
    with _sandbox._errors():
        wanted_id = _check_uuid(schedule_id, "schedule id")
        if cron is not None:
            _check_cron(cron)
        given_overrides = _flag_overrides(
            size=size,
            ttl=ttl,
            network=network,
            static_mcp=static_mcp,
            secret=secret,
            privileged=privileged,
            on_timeout=on_timeout,
        )
        other_changes = (
            setup_target is not None
            or cron is not None
            or timezone is not None
            or prompt is not None
            or bool(given_overrides)
        )
        if not other_changes and enabled is None:
            raise _push.PushRefused("nothing to update")
        login = _push.load_login()
        setup_name: str | None = None
        advice = f"the save may have landed; check `{COMMAND} sandbox schedule ls`"
        with _push.client() as http:
            if not other_changes:
                with _sandbox._unsure(advice):
                    row = _request(
                        "PATCH",
                        f"/sandbox-schedules/{wanted_id}",
                        login=login,
                        client=http,
                        json={"enabled": enabled},
                    )
            else:
                current = _find_schedule(wanted_id, login=login, client=http)
                if setup_target is not None:
                    setups = _sandbox.request(
                        "GET", "/sandbox-setups", login=login, client=http
                    )
                    setup = _sandbox_template._pick(setup_target, setups, "no setup")
                else:
                    setup = _sandbox.request(
                        "GET",
                        f"/sandbox-setups/{current['setup_id']}",
                        login=login,
                        client=http,
                    )
                setup_name = setup["name"]
                _, access = _setup_access(setup)
                stored_overrides = dict(current.get("overrides") or {})
                merged = {**stored_overrides, **given_overrides}
                if prompt is not None:
                    merged.pop("prompt", None)
                if secret is not None and sorted(secret) == sorted(access["secrets"]):
                    merged.pop("secrets", None)
                if static_mcp is not None and sorted(static_mcp) == sorted(
                    access["mcp"]
                ):
                    merged.pop("mcp", None)
                effective_secrets = (
                    list(secret)
                    if secret is not None
                    else list(merged.get("secrets", access["secrets"]))
                )
                personal = _confirm_personal_keys(
                    setup,
                    effective_secrets,
                    secret,
                    action="saved",
                    login=login,
                    client=http,
                    always_warn_and_ask=True,
                )
                body: dict[str, Any] = {"personal_secrets": personal}
                if setup_target is not None:
                    body["setup_id"] = setup["setup_id"]
                if cron is not None:
                    body["cron"] = cron
                if timezone is not None:
                    body["timezone"] = timezone
                if enabled is not None:
                    body["enabled"] = enabled
                if prompt is not None:
                    body["prompt"] = prompt
                if given_overrides or merged != stored_overrides:
                    body["overrides"] = merged
                with _sandbox._unsure(advice):
                    row = _request(
                        "PATCH",
                        f"/sandbox-schedules/{wanted_id}",
                        login=login,
                        client=http,
                        json=body,
                    )
    if as_json:
        typer.echo(json.dumps(row, indent=2))
    else:
        _print_schedule_summary("Updated", row, setup_name)


@app.command("rm")
def schedule_rm(
    schedule_id: _ScheduleIdArg,
    force: _ForceOption = False,
    as_json: _JsonOption = False,
) -> None:
    """Delete a schedule; running sandboxes stay."""
    with _sandbox._errors():
        wanted = _check_uuid(schedule_id, "schedule id")
        if not force and not _sandbox._is_tty():
            raise _push.PushRefused(
                "cannot confirm without a terminal; pass --force to delete "
                "(running sandboxes stay)"
            )
        if not force and not _sandbox._confirm(
            f"Delete schedule {_sandbox._cell(wanted)}? Running sandboxes stay."
        ):
            raise typer.Exit(1)
        login = _push.load_login()
        listing = f"{COMMAND} sandbox schedule ls"
        name = f"schedule {_sandbox._cell(wanted)}"
        check = f"{name} may be deleted, check `{listing}`"
        with _push.client() as http:
            try:
                with _sandbox._unsure(check):
                    _request(
                        "DELETE",
                        f"/sandbox-schedules/{wanted}",
                        login=login,
                        client=http,
                    )
            except _sandbox.Refused as exc:
                if exc.status == 404 and str(exc) != _NO_SANDBOXES:
                    raise _push.PushRefused(f"{name} was already gone") from None
                raise
    if as_json:
        typer.echo(json.dumps({"schedule_id": wanted, "action": "deleted"}))
    else:
        typer.echo(f"deleted schedule {_sandbox._cell(wanted)}")


@app.command("run")
def schedule_run(
    schedule_id: _ScheduleIdArg,
    secret: _SecretOption = None,
    static_mcp: _McpOption = None,
    as_json: _JsonOption = False,
) -> None:
    """Launch a sandbox now from a schedule's setup and overrides."""
    with _sandbox._errors():
        login = _push.load_login()
        with _push.client() as http:
            current = _find_schedule(schedule_id, login=login, client=http)
            setup = _sandbox.request(
                "GET",
                f"/sandbox-setups/{current['setup_id']}",
                login=login,
                client=http,
            )
            revision = _sandbox._field(setup, "revision")
            manifest, access = _setup_access(setup)
            stored_overrides = dict(current.get("overrides") or {})
            effective_secrets = (
                list(secret)
                if secret is not None
                else list(stored_overrides.get("secrets", access["secrets"]))
            )
            effective_mcp = (
                list(static_mcp)
                if static_mcp is not None
                else list(stored_overrides.get("mcp", access["mcp"]))
            )
            _confirm_personal_keys(
                setup,
                effective_secrets,
                secret,
                action="launched",
                login=login,
                client=http,
                effective_mcp=effective_mcp,
                explicit_mcp=static_mcp,
            )
            body: dict[str, Any] = {
                "setup_id": current["setup_id"],
                "revision_id": revision["revision_id"],
                **stored_overrides,
            }
            if current.get("prompt"):
                body["prompt"] = current["prompt"]
            elif "prompt" in stored_overrides:
                body["prompt"] = stored_overrides["prompt"]
            body["on_timeout"] = (
                stored_overrides.get("on_timeout")
                or manifest.get("on_timeout")
                or "delete"
            )
            if secret is not None:
                body["secrets"] = list(secret)
            if static_mcp is not None:
                body["mcp"] = list(static_mcp)
            advice = f"the sandbox may be running; check `{COMMAND} sandbox ls`"
            with _sandbox._unsure(advice):
                launched = _sandbox.request(
                    "POST",
                    "/sandboxes",
                    login=login,
                    client=http,
                    json=body,
                )
    if as_json:
        typer.echo(json.dumps(launched, indent=2))
        return
    sandbox_id = _sandbox._cell(launched["sandbox_id"])
    name = _sandbox._cell(launched["name"])
    typer.echo(f"Launched sandbox {sandbox_id} ({name})")
    typer.echo(f"Expires  {_sandbox._format_timestamp(launched.get('expires_at'))}")
