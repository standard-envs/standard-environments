"""`se sandbox schedule create`, `ls`, `inspect`, `update`, `rm` and `run`."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from test_sandbox import _mock_http, sandbox_env  # noqa: F401
from typer.testing import CliRunner

from ge_cli.main import app
from ge_cli_core.sandbox_manifest import SandboxSection

SETUP_ID = "11111111-1111-4111-8111-111111111111"
OTHER_SETUP_ID = "22222222-2222-4222-8222-222222222222"
REV_ID = "33333333-3333-4333-8333-333333333333"
SCHED_ID = "44444444-4444-4444-8444-444444444444"
SANDBOX_ID = "55555555-5555-4555-8555-555555555555"
ORG_ID = "99999999-9999-4999-8999-999999999999"
OTHER_ORG_ID = "88888888-8888-4888-8888-888888888888"

pytestmark = pytest.mark.usefixtures("sandbox_env")


def _setup_row(
    setup_id: str = SETUP_ID,
    name: str = "build",
    org: str | None = ORG_ID,
    *,
    secrets: list[str] | None = None,
    mcp: list[str] | None = None,
    on_timeout: str | None = None,
) -> dict[str, Any]:
    """Build a server-shaped `SetupDetail` row."""
    section = SandboxSection(name=name, size="large").model_dump()
    section["access"]["secrets"] = list(secrets or [])
    section["access"]["mcp"] = list(mcp or [])
    if on_timeout is not None:
        section["on_timeout"] = on_timeout
    return {
        "setup_id": setup_id,
        "name": name,
        "user_id": "user-1",
        "organization_id": org,
        "manifest_path": "se.toml",
        "repo": None,
        "branch": None,
        "model_sign_in": None,
        "created_at": "2026-12-23T09:00:00Z",
        "revision": {
            "setup_id": setup_id,
            "revision_id": REV_ID,
            "number": 3,
            "build_hash": "b" * 64,
            "source_digest": "d" * 64,
            "commit_sha": None,
            "manifest": section,
            "created_by": "user-1",
            "created_at": "2026-12-24T11:00:00Z",
        },
        "latest_image": None,
        "ready_for_current_revision": True,
        "image_state": "ready",
        "image_error": None,
        "ready_image_size_gib": 100,
    }


def _schedule_row(
    schedule_id: str = SCHED_ID,
    setup_id: str = SETUP_ID,
    *,
    owner_key: str = f"org_member:{ORG_ID}",
    cron: str = "0 9 * * 1-5",
    timezone: str = "Europe/London",
    enabled: bool = True,
    prompt: str = "check open issues",
    overrides: dict[str, Any] | None = None,
    next_run_at: str | None = "2026-12-28T09:00:00Z",
    last_sandbox_id: str | None = SANDBOX_ID,
    last_run_at: str | None = "2026-12-25T09:00:00Z",
    last_outcome: str | None = "started",
) -> dict[str, Any]:
    """Build a server-shaped `ScheduleRead` row."""
    return {
        "schedule_id": schedule_id,
        "setup_id": setup_id,
        "owner_key": owner_key,
        "user_id": "user-1",
        "cron": cron,
        "timezone": timezone,
        "enabled": enabled,
        "prompt": prompt,
        "overrides": dict(overrides or {}),
        "created_at": "2026-12-23T09:00:00Z",
        "next_run_at": next_run_at,
        "last_sandbox_id": last_sandbox_id,
        "last_run_at": last_run_at,
        "last_outcome": last_outcome,
    }


def _secret_entry(
    name: str,
    *,
    owner_key: str = "user:user-1",
    selected: bool = True,
    source: str = "sandbox",
) -> dict[str, Any]:
    """Build a server-shaped `Entry` row from `GET /sandbox-secrets`."""
    return {
        "source": source,
        "owner_key": owner_key,
        "name": name,
        "kind": "stand_in",
        "hosts": ["api.example.com"],
        "header": "Authorization",
        "value_format": "Bearer {value}",
        "secret_id": "66666666-6666-4666-8666-666666666666",
        "label": None,
        "available": True,
        "selected": selected,
    }


def _sandbox_row(
    sandbox_id: str = SANDBOX_ID,
    name: str = "build",
    expires_at: str = "2026-12-25T10:00:00Z",
) -> dict[str, Any]:
    """Build a minimal `SandboxRead` returned by `POST /sandboxes`."""
    return {
        "sandbox_id": sandbox_id,
        "setup_id": SETUP_ID,
        "revision_id": REV_ID,
        "image_id": None,
        "name": name,
        "user_id": "user-1",
        "organization_id": ORG_ID,
        "size": "large",
        "vcpus": 8,
        "memory_gib": 16,
        "disk_gib": 100,
        "hourly_price_micros": None,
        "state": "starting",
        "end_reason": None,
        "error": None,
        "launched_by": "user",
        "launched_from": None,
        "prompt": "",
        "network": "open",
        "privileged": True,
        "repo": None,
        "branch": None,
        "mcp": [],
        "tailnet": None,
        "created_at": "2026-12-25T09:00:00Z",
        "started_at": None,
        "ready_at": None,
        "expires_at": expires_at,
        "keep_until": None,
        "ended_at": None,
        "on_timeout": "delete",
    }


def _assert_agreed(
    effective_secrets: list[str],
    entries: list[dict[str, Any]],
    personal_secrets: list[str],
    *,
    is_own: bool,
) -> None:
    """Mirror the server's `KeyNotAgreed` rule for personal keys in a shared org."""
    if is_own:
        return
    for name in effective_secrets:
        is_personal = any(
            entry["name"] == name
            and entry["selected"]
            and entry["owner_key"] == "user:user-1"
            for entry in entries
        )
        assert not is_personal or name in personal_secrets, name


def test_schedule_create_maps_overrides_and_sends_personal_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Create maps flags into `overrides`, confirms personal keys, and sends them."""
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    entries = [
        _secret_entry("MY_KEY", owner_key="user:user-1"),
        _secret_entry("ORG_KEY", owner_key=f"org_member:{ORG_ID}"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-setups":
            return httpx.Response(200, json=[_setup_row(secrets=["MY_KEY", "ORG_KEY"])])
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            assert request.url.params.get("organization_id") == ORG_ID
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "POST" and path == "/sandbox-schedules":
            body = json.loads(request.content)
            captured.append(body)
            _assert_agreed(
                ["MY_KEY", "ORG_KEY"],
                entries,
                body["personal_secrets"],
                is_own=False,
            )
            return httpx.Response(
                201,
                json=_schedule_row(prompt=body["prompt"], overrides=body["overrides"]),
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    def confirm(msg: str) -> bool:
        """Record the confirmation prompt and approve it."""
        prompts.append(msg)
        return True

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", confirm)

    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "schedule",
            "create",
            "build",
            "--cron",
            "0 9 * * 1-5",
            "--timezone",
            "Europe/London",
            "--prompt",
            "check open issues",
            "--type",
            "small",
            "--ttl",
            "2h",
            "--network",
            "list",
            "--static-mcp",
            "linear",
            "--no-privileged",
            "--on-timeout",
            "delete",
        ],
    )

    assert result.exit_code == 0, result.output
    assert prompts == ["Use your own keys?"]
    assert (
        "MY_KEY: Members of Acme can use this while the sandbox runs." in result.output
    )
    assert len(captured) == 1
    assert captured[0] == {
        "setup_id": SETUP_ID,
        "cron": "0 9 * * 1-5",
        "timezone": "Europe/London",
        "enabled": True,
        "prompt": "check open issues",
        "overrides": {
            "size": "small",
            "stop_after": "2h",
            "network": "list",
            "mcp": ["linear"],
            "privileged": False,
            "on_timeout": "delete",
        },
        "personal_secrets": ["MY_KEY"],
    }
    assert f"Created schedule {SCHED_ID}" in result.output
    assert "2026-12-28 09:00 UTC" in result.output


def test_create_with_explicit_personal_secret_three_cases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit `--secret MY_KEY`: TTY warns and asks; non-TTY warns and sends."""
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-setups":
            return httpx.Response(200, json=[_setup_row(secrets=["MY_KEY"])])
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "POST" and path == "/sandbox-schedules":
            body = json.loads(request.content)
            captured.append(body)
            _assert_agreed(["MY_KEY"], entries, body["personal_secrets"], is_own=False)
            return httpx.Response(201, json=_schedule_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    def confirm_decline(msg: str) -> bool:
        """Record the confirmation prompt and decline it."""
        prompts.append(msg)
        return False

    def confirm_approve(msg: str) -> bool:
        """Record the confirmation prompt and approve it."""
        prompts.append(msg)
        return True

    _mock_http(monkeypatch, handler)
    warning = "MY_KEY: Members of Acme can use this while the sandbox runs."
    args = [
        "sandbox",
        "schedule",
        "create",
        "build",
        "--cron",
        "0 9 * * *",
        "--secret",
        "MY_KEY",
    ]

    # Case 1: terminal and named -> warn and ask; decline sends nothing, approve sends.
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", confirm_decline)
    declined = CliRunner().invoke(app, args)
    assert declined.exit_code == 2
    assert warning in declined.output
    assert prompts == ["Use your own keys?"]
    assert captured == []

    monkeypatch.setattr("ge_cli._sandbox._confirm", confirm_approve)
    approved = CliRunner().invoke(app, args)
    assert approved.exit_code == 0, approved.output
    assert warning in approved.output
    assert prompts == ["Use your own keys?", "Use your own keys?"]
    assert len(captured) == 1
    assert captured[0]["personal_secrets"] == ["MY_KEY"]
    assert captured[0]["overrides"] == {"secrets": ["MY_KEY"]}

    # Case 2: no terminal and named -> warned and sent.
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    non_tty = CliRunner().invoke(app, args)
    assert non_tty.exit_code == 0, non_tty.output
    assert warning in non_tty.output
    assert len(captured) == 2
    assert captured[1]["personal_secrets"] == ["MY_KEY"]
    assert captured[1]["overrides"] == {"secrets": ["MY_KEY"]}


def test_update_with_explicit_personal_secret_warns_and_asks_on_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`update --secret MY_KEY` warns and asks on a TTY; warns and sends without one."""
    captured: list[dict[str, Any]] = []
    prompts: list[str] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[_schedule_row()])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(secrets=["MY_KEY"]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "PATCH" and path == f"/sandbox-schedules/{SCHED_ID}":
            body = json.loads(request.content)
            captured.append(body)
            _assert_agreed(["MY_KEY"], entries, body["personal_secrets"], is_own=False)
            return httpx.Response(200, json=_schedule_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    def confirm_decline(msg: str) -> bool:
        """Record the confirmation prompt and decline it."""
        prompts.append(msg)
        return False

    _mock_http(monkeypatch, handler)
    warning = "MY_KEY: Members of Acme can use this while the sandbox runs."
    args = ["sandbox", "schedule", "update", SCHED_ID, "--secret", "MY_KEY"]

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", confirm_decline)
    declined = CliRunner().invoke(app, args)
    assert declined.exit_code == 2
    assert warning in declined.output
    assert prompts == ["Use your own keys?"]
    assert captured == []

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    non_tty = CliRunner().invoke(app, args)
    assert non_tty.exit_code == 0, non_tty.output
    assert warning in non_tty.output
    assert len(captured) == 1
    assert captured[0]["personal_secrets"] == ["MY_KEY"]


def test_personal_workspace_shared_setup_warning_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shared setup in a personal workspace uses the page's exact warning sentence."""
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-setups":
            return httpx.Response(
                200, json=[_setup_row(org=ORG_ID, secrets=["MY_KEY"])]
            )
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app, ["sandbox", "schedule", "create", "build", "--cron", "0 9 * * *"]
    )
    assert result.exit_code == 2
    assert (
        "MY_KEY: Others can edit this setup, so they can use this while the "
        "sandbox runs."
    ) in result.output


def test_create_non_tty_personal_key_refuses_and_lists_all_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-TTY unconfirmed personal keys exit 2 and list every `--secret` flag."""
    entries = [
        _secret_entry("MY_KEY", owner_key="user:user-1"),
        _secret_entry("ORG_KEY", owner_key=f"org_member:{ORG_ID}"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-setups":
            return httpx.Response(200, json=[_setup_row(secrets=["MY_KEY", "ORG_KEY"])])
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app, ["sandbox", "schedule", "create", "build", "--cron", "0 9 * * *"]
    )

    assert result.exit_code == 2
    assert "Members of Acme can use this while the sandbox runs." in result.output
    assert "--secret MY_KEY --secret ORG_KEY" in result.output
    assert "nothing was saved" in result.output


def test_create_rejects_bad_cron_and_bad_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invalid cron or TTL fails with exit 2 before calling the API."""
    seen = _mock_http(
        monkeypatch, lambda r: (_ for _ in ()).throw(AssertionError(str(r.url)))
    )

    bad_cron = CliRunner().invoke(
        app, ["sandbox", "schedule", "create", "build", "--cron", "0 0 9 * * *"]
    )
    bad_ttl = CliRunner().invoke(
        app,
        [
            "sandbox",
            "schedule",
            "create",
            "build",
            "--cron",
            "0 9 * * *",
            "--ttl",
            "5s",
        ],
    )

    assert bad_cron.exit_code == 2
    assert "5 fields" in bad_cron.output
    assert bad_ttl.exit_code == 2
    assert seen == []


def test_create_rejects_org_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """`create` omits `--org` because the server files by workspace."""
    _mock_http(monkeypatch, lambda r: (_ for _ in ()).throw(AssertionError(str(r.url))))
    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "schedule",
            "create",
            "build",
            "--cron",
            "0 9 * * *",
            "--org",
            ORG_ID,
        ],
    )
    assert result.exit_code == 2


def test_schedule_ls_formats_filters_quiet_and_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ls` resolves setup names, falls back to id, filters `--org` and `-q`."""
    rows = [
        _schedule_row(SCHED_ID, SETUP_ID, owner_key=f"org_member:{ORG_ID}"),
        _schedule_row(
            OTHER_SETUP_ID,
            OTHER_SETUP_ID,
            owner_key=f"org_member:{OTHER_ORG_ID}",
            enabled=False,
            next_run_at=None,
            last_outcome=None,
        ),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=rows)
        if path == "/sandbox-setups":
            return httpx.Response(200, json=[_setup_row()])
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)

    table = CliRunner().invoke(app, ["sandbox", "schedule", "ls"])
    assert table.exit_code == 0, table.output
    assert "SETUP" in table.output
    assert "build" in table.output
    assert OTHER_SETUP_ID in table.output
    assert "started" in table.output

    filtered = CliRunner().invoke(app, ["sandbox", "schedule", "ls", "--org", ORG_ID])
    assert filtered.exit_code == 0, filtered.output
    assert SCHED_ID in filtered.output
    assert OTHER_ORG_ID not in filtered.output
    assert OTHER_SETUP_ID not in filtered.output

    quiet = CliRunner().invoke(app, ["sandbox", "schedule", "ls", "-q"])
    assert quiet.exit_code == 0
    assert quiet.output.splitlines() == [SCHED_ID, OTHER_SETUP_ID]

    as_json = CliRunner().invoke(
        app, ["sandbox", "schedule", "ls", "--org", ORG_ID, "--json"]
    )
    assert as_json.exit_code == 0
    assert [row["schedule_id"] for row in json.loads(as_json.output)] == [SCHED_ID]


def test_schedule_inspect_filters_list_and_missing_exits_2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`inspect` reads `GET /sandbox-schedules` only and fails cleanly when missing."""
    row = _schedule_row(overrides={"on_timeout": "delete", "privileged": False})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[row])
        raise AssertionError(f"unexpected {request.method} {path}")

    seen = _mock_http(monkeypatch, handler)

    found = CliRunner().invoke(app, ["sandbox", "schedule", "inspect", SCHED_ID])
    assert found.exit_code == 0, found.output
    assert f"ID            {SCHED_ID}" in found.output
    assert "on_timeout=delete, privileged=false" in found.output
    assert "Last outcome  started" in found.output
    assert seen == [("GET", "/sandbox-schedules", {})]

    as_json = CliRunner().invoke(
        app, ["sandbox", "schedule", "inspect", SCHED_ID, "--json"]
    )
    assert as_json.exit_code == 0
    assert json.loads(as_json.output)["schedule_id"] == SCHED_ID

    missing = CliRunner().invoke(
        app, ["sandbox", "schedule", "inspect", OTHER_SETUP_ID]
    )
    assert missing.exit_code == 2
    assert "no schedule" in missing.output


def test_schedule_update_enabled_only_skips_setup_and_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--no-enabled` alone sends `{"enabled": false}` and calls no other route."""
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if request.method == "PATCH" and path == f"/sandbox-schedules/{SCHED_ID}":
            body = json.loads(request.content)
            captured.append(body)
            return httpx.Response(
                200, json=_schedule_row(enabled=False, next_run_at=None)
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    seen = _mock_http(monkeypatch, handler)

    result = CliRunner().invoke(
        app, ["sandbox", "schedule", "update", SCHED_ID, "--no-enabled"]
    )
    assert result.exit_code == 0, result.output
    assert seen == [("PATCH", f"/sandbox-schedules/{SCHED_ID}", {})]
    assert captured == [{"enabled": False}]


def test_schedule_update_merges_overrides_drops_matching_setup_list_and_clears_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Update merges overrides, drops setup-equal lists and keeps `personal_secrets`."""
    captured: list[dict[str, Any]] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    existing = _schedule_row(
        prompt="old",
        overrides={
            "disk_gb": 200,
            "tailnet": "corp",
            "repo": "acme/demo",
            "branch": "main",
            "prompt": "override prompt",
            "secrets": ["OTHER"],
            "mcp": ["notion"],
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(
                200, json=_setup_row(secrets=["MY_KEY"], mcp=["linear"])
            )
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "PATCH" and path == f"/sandbox-schedules/{SCHED_ID}":
            body = json.loads(request.content)
            captured.append(body)
            _assert_agreed(["MY_KEY"], entries, body["personal_secrets"], is_own=False)
            return httpx.Response(
                200,
                json=_schedule_row(prompt=body["prompt"], overrides=body["overrides"]),
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "schedule",
            "update",
            SCHED_ID,
            "--prompt",
            "",
            "--secret",
            "MY_KEY",
            "--static-mcp",
            "linear",
        ],
    )

    assert result.exit_code == 0, result.output
    assert len(captured) == 1
    assert captured[0] == {
        "prompt": "",
        "overrides": {
            "disk_gb": 200,
            "tailnet": "corp",
            "repo": "acme/demo",
            "branch": "main",
        },
        "personal_secrets": ["MY_KEY"],
    }


def test_schedule_update_without_secret_flag_confirms_existing_personal_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing cron without `--secret` confirms personal keys already in `overrides`."""
    captured: list[dict[str, Any]] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    existing = _schedule_row(overrides={"secrets": ["MY_KEY"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(secrets=[]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "PATCH" and path == f"/sandbox-schedules/{SCHED_ID}":
            body = json.loads(request.content)
            captured.append(body)
            _assert_agreed(["MY_KEY"], entries, body["personal_secrets"], is_own=False)
            return httpx.Response(200, json=_schedule_row(cron=body["cron"]))
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    refused = CliRunner().invoke(
        app, ["sandbox", "schedule", "update", SCHED_ID, "--cron", "0 10 * * *"]
    )
    assert refused.exit_code == 2
    assert "--secret MY_KEY" in refused.output
    assert captured == []

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", lambda _: True)
    ok = CliRunner().invoke(
        app, ["sandbox", "schedule", "update", SCHED_ID, "--cron", "0 10 * * *"]
    )
    assert ok.exit_code == 0, ok.output
    assert captured == [{"cron": "0 10 * * *", "personal_secrets": ["MY_KEY"]}]


def test_schedule_update_requires_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """`update` with no fields exits 2 before making HTTP calls."""
    seen = _mock_http(
        monkeypatch, lambda r: (_ for _ in ()).throw(AssertionError(str(r.url)))
    )
    result = CliRunner().invoke(app, ["sandbox", "schedule", "update", SCHED_ID])
    assert result.exit_code == 2
    assert seen == []


def test_schedule_rm_prompts_and_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """`rm` refuses non-TTY without `-f`, stops on decline, and deletes with `-f`."""
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if request.method == "DELETE" and path == f"/sandbox-schedules/{SCHED_ID}":
            deleted.append(path)
            return httpx.Response(204)
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)
    non_tty = CliRunner().invoke(app, ["sandbox", "schedule", "rm", SCHED_ID])
    assert non_tty.exit_code == 2
    assert "--force" in non_tty.output
    assert deleted == []

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", lambda _: False)
    declined = CliRunner().invoke(app, ["sandbox", "schedule", "rm", SCHED_ID])
    assert declined.exit_code == 1
    assert deleted == []

    forced = CliRunner().invoke(app, ["sandbox", "schedule", "rm", SCHED_ID, "-f"])
    assert forced.exit_code == 0, forced.output
    assert deleted == [f"/sandbox-schedules/{SCHED_ID}"]
    assert f"deleted schedule {SCHED_ID}" in forced.output


def test_schedule_run_forwards_all_overrides_and_never_patches_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run` sends `revision_id`, all overrides top-level and default `on_timeout`."""
    launched: list[dict[str, Any]] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    existing = _schedule_row(
        prompt="",
        overrides={
            "size": "small",
            "disk_gb": 150,
            "stop_after": "3h",
            "prompt": "fallback prompt",
            "network": "list",
            "privileged": False,
            "mcp": ["linear"],
            "tailnet": "corp",
            "repo": "acme/demo",
            "branch": "main",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(
                200, json=_setup_row(secrets=["MY_KEY"], on_timeout=None)
            )
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "POST" and path == "/sandboxes":
            body = json.loads(request.content)
            launched.append(body)
            return httpx.Response(201, json=_sandbox_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    seen = _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    refused = CliRunner().invoke(app, ["sandbox", "schedule", "run", SCHED_ID])
    assert refused.exit_code == 2
    assert "--secret MY_KEY" in refused.output
    assert launched == []

    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", lambda _: True)
    ok = CliRunner().invoke(app, ["sandbox", "schedule", "run", SCHED_ID])
    assert ok.exit_code == 0, ok.output
    assert all(method != "PATCH" for method, _, _ in seen)
    assert launched == [
        {
            "setup_id": SETUP_ID,
            "revision_id": REV_ID,
            "size": "small",
            "disk_gb": 150,
            "stop_after": "3h",
            "prompt": "fallback prompt",
            "network": "list",
            "privileged": False,
            "mcp": ["linear"],
            "tailnet": "corp",
            "repo": "acme/demo",
            "branch": "main",
            "on_timeout": "delete",
        }
    ]
    assert "organization_id" not in launched[0]
    assert "personal_secrets" not in launched[0]
    assert f"Launched sandbox {SANDBOX_ID} (build)" in ok.output
    assert "2026-12-25 10:00 UTC" in ok.output


def test_schedule_update_drops_reordered_setup_equal_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reordered `--secret` or `--static-mcp` equal to the setup drops the override."""
    captured: list[dict[str, Any]] = []
    existing = _schedule_row(overrides={"secrets": ["OLD"], "mcp": ["old-mcp"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(
                200, json=_setup_row(secrets=["A", "B"], mcp=["linear", "notion"])
            )
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": []})
        if request.method == "PATCH" and path == f"/sandbox-schedules/{SCHED_ID}":
            body = json.loads(request.content)
            captured.append(body)
            return httpx.Response(200, json=_schedule_row(overrides=body["overrides"]))
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app,
        [
            "sandbox",
            "schedule",
            "update",
            SCHED_ID,
            "--secret",
            "B",
            "--secret",
            "A",
            "--static-mcp",
            "notion",
            "--static-mcp",
            "linear",
        ],
    )
    assert result.exit_code == 0, result.output
    assert captured == [{"personal_secrets": [], "overrides": {}}]


def test_schedule_run_secret_override_setup_on_timeout_and_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run --secret` skips prompt, keeps setup `on_timeout`, and prints 409 detail."""
    launched: list[dict[str, Any]] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    existing = _schedule_row(prompt="hi", overrides={"secrets": ["OLD_KEY"]})
    detail = "This setup has a newer revision. Load it and try again."

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(
                200, json=_setup_row(secrets=["MY_KEY"], on_timeout="stop")
            )
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if request.method == "POST" and path == "/sandboxes":
            launched.append(json.loads(request.content))
            return httpx.Response(409, json={"detail": detail})
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    conflict = CliRunner().invoke(
        app, ["sandbox", "schedule", "run", SCHED_ID, "--secret", "MY_KEY"]
    )
    assert conflict.exit_code == 2
    assert detail in conflict.output
    assert launched == [
        {
            "setup_id": SETUP_ID,
            "revision_id": REV_ID,
            "secrets": ["MY_KEY"],
            "prompt": "hi",
            "on_timeout": "stop",
        }
    ]
    assert "personal_secrets" not in launched[0]


@pytest.mark.parametrize(
    "detail",
    [
        "This network setting is not available yet.",
        "Build this setup before launching it.",
        "This size has no price now. Choose another size.",
    ],
)
def test_schedule_run_preserves_every_409_detail(
    monkeypatch: pytest.MonkeyPatch, detail: str
) -> None:
    """`run` prints the server's own sentence for every 409 response."""
    existing = _schedule_row(prompt="hi", overrides={})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(secrets=[]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if request.method == "POST" and path == "/sandboxes":
            return httpx.Response(409, json={"detail": detail})
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(app, ["sandbox", "schedule", "run", SCHED_ID])
    assert result.exit_code == 2
    assert detail in result.output


def _connection_entry(server: str, *, owner_key: str = "user:user-1") -> dict[str, Any]:
    """Build a server-shaped connection row from `GET /sandbox-connections`."""
    return {
        "connection_id": "77777777-7777-4777-8777-777777777777",
        "user_id": "user-1",
        "organization_id": None if owner_key.startswith("user:") else ORG_ID,
        "owner_key": owner_key,
        "server": server,
        "url": f"https://{server}.example.com/mcp",
        "state": "connected",
        "sign_in": "oauth",
        "secret_id": None,
        "secret_name": None,
        "secret_revoked": False,
        "account_label": "me@example.com",
        "approved_by": "user-1",
        "approved_by_name": "Me",
        "allowed_tools": None,
        "created_at": "2026-12-23T09:00:00Z",
    }


def _connections_payload(
    servers: list[dict[str, str]], connections: list[dict[str, Any]]
) -> dict[str, Any]:
    """Build a server-shaped `SandboxConnectionsRead` response payload."""
    return {"servers": servers, "connections": connections}


def test_schedule_run_tty_asks_once_for_personal_keys_and_mcp_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run` in a personal workspace warns for keys and MCP servers and asks once."""
    launched: list[dict[str, Any]] = []
    prompts: list[str] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    payload = _connections_payload(
        [{"key": "linear", "name": "Linear"}, {"key": "github", "name": "GitHub"}],
        [
            _connection_entry("linear", owner_key="user:user-1"),
            _connection_entry("github", owner_key=f"org_member:{ORG_ID}"),
        ],
    )
    existing = _schedule_row(overrides={"mcp": ["linear", "github"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(org=ORG_ID, secrets=["MY_KEY"]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if path == "/sandbox-connections":
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path == "/sandboxes":
            launched.append(json.loads(request.content))
            return httpx.Response(201, json=_sandbox_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    def confirm_approve(msg: str) -> bool:
        """Record the single confirmation prompt and approve it."""
        prompts.append(msg)
        return True

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: True)
    monkeypatch.setattr("ge_cli._sandbox._confirm", confirm_approve)

    result = CliRunner().invoke(app, ["sandbox", "schedule", "run", SCHED_ID])
    assert result.exit_code == 0, result.output
    assert (
        "MY_KEY: Others can edit this setup, so they can use this while the "
        "sandbox runs."
    ) in result.output
    assert (
        "Linear: Others can edit this setup, so they can use this while the "
        "sandbox runs."
    ) in result.output
    assert "GitHub:" not in result.output
    assert len(prompts) == 1
    assert len(launched) == 1


def test_schedule_run_non_tty_unnamed_mcp_refuses_and_lists_all_flags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-TTY `run` refuses unnamed personal MCP servers and lists both flag types."""
    launched: list[dict[str, Any]] = []
    entries = [_secret_entry("MY_KEY", owner_key="user:user-1")]
    payload = _connections_payload(
        [{"key": "linear", "name": "Linear"}],
        [_connection_entry("linear", owner_key="user:user-1")],
    )
    existing = _schedule_row(overrides={"mcp": ["linear"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(org=ORG_ID, secrets=["MY_KEY"]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if path == "/sandbox-secrets":
            return httpx.Response(200, json={"presets": {}, "entries": entries})
        if path == "/sandbox-connections":
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path == "/sandboxes":
            launched.append(json.loads(request.content))
            return httpx.Response(201, json=_sandbox_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app, ["sandbox", "schedule", "run", SCHED_ID, "--secret", "MY_KEY"]
    )
    assert result.exit_code == 2
    assert (
        "Linear: Others can edit this setup, so they can use this while the "
        "sandbox runs."
    ) in result.output
    assert "--secret MY_KEY" in result.output
    assert "--static-mcp linear" in result.output
    assert "nothing was launched" in result.output
    assert launched == []


def test_schedule_run_with_static_mcp_skips_prompt_and_sends_mcp_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run --static-mcp linear` skips prompting in non-TTY and sends `mcp`."""
    launched: list[dict[str, Any]] = []
    payload = _connections_payload(
        [{"key": "linear", "name": "Linear"}],
        [_connection_entry("linear", owner_key="user:user-1")],
    )
    existing = _schedule_row(prompt="hi", overrides={"mcp": ["notion"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/identity/current":
            return httpx.Response(200, json={"user_id": "user-1"})
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(org=ORG_ID, secrets=[]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": None, "name": None})
        if path == "/sandbox-connections":
            return httpx.Response(200, json=payload)
        if request.method == "POST" and path == "/sandboxes":
            launched.append(json.loads(request.content))
            return httpx.Response(201, json=_sandbox_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(
        app, ["sandbox", "schedule", "run", SCHED_ID, "--static-mcp", "linear"]
    )
    assert result.exit_code == 0, result.output
    assert launched == [
        {
            "setup_id": SETUP_ID,
            "revision_id": REV_ID,
            "mcp": ["linear"],
            "prompt": "hi",
            "on_timeout": "delete",
        }
    ]


def test_schedule_run_in_org_workspace_asks_nothing_about_mcp_servers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In an org workspace `run` never queries `/sandbox-connections` or asks."""
    launched: list[dict[str, Any]] = []
    existing = _schedule_row(prompt="hi", overrides={"mcp": ["linear"]})

    def handler(request: httpx.Request) -> httpx.Response:
        """Serve mock API responses for this test."""
        path = request.url.path.removeprefix("/api/ge")
        if path == "/sandbox-schedules":
            return httpx.Response(200, json=[existing])
        if path == f"/sandbox-setups/{SETUP_ID}":
            return httpx.Response(200, json=_setup_row(org=ORG_ID, secrets=[]))
        if path == "/sandbox-workspace":
            return httpx.Response(200, json={"organization_id": ORG_ID, "name": "Acme"})
        if request.method == "POST" and path == "/sandboxes":
            launched.append(json.loads(request.content))
            return httpx.Response(201, json=_sandbox_row())
        raise AssertionError(f"unexpected {request.method} {path}")

    seen = _mock_http(monkeypatch, handler)
    monkeypatch.setattr("ge_cli._sandbox._is_tty", lambda: False)

    result = CliRunner().invoke(app, ["sandbox", "schedule", "run", SCHED_ID])
    assert result.exit_code == 0, result.output
    assert all(path != "/sandbox-connections" for _, path, _ in seen)
    assert len(launched) == 1


def test_schedule_404_reports_no_sandboxes(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unrouted `/sandbox-schedules` 404 prints the no-sandboxes sentence."""
    _mock_http(
        monkeypatch,
        lambda _: httpx.Response(404, json={"detail": "Not Found"}),
    )
    result = CliRunner().invoke(app, ["sandbox", "schedule", "ls"])
    assert result.exit_code == 2
    assert "This server does not run sandboxes." in result.output

    update = CliRunner().invoke(
        app, ["sandbox", "schedule", "update", SCHED_ID, "--no-enabled"]
    )
    assert update.exit_code == 2
    assert "This server does not run sandboxes." in update.output

    rm = CliRunner().invoke(app, ["sandbox", "schedule", "rm", SCHED_ID, "-f"])
    assert rm.exit_code == 2
    assert "This server does not run sandboxes." in rm.output

    # A real server returning `"no such schedule"` keeps the missing-schedule message.
    _mock_http(
        monkeypatch,
        lambda _: httpx.Response(404, json={"detail": "no such schedule"}),
    )
    gone = CliRunner().invoke(app, ["sandbox", "schedule", "rm", SCHED_ID, "-f"])
    assert gone.exit_code == 2
    assert f"schedule {SCHED_ID} was already gone" in gone.output
